import asyncio
import hashlib
import hmac
import html
import logging
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlencode, urlsplit

import aiohttp
from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("nerox-verification")

DISCORD_API = "https://discord.com/api/v10"
STATE_COOKIE = "nerox_oauth_state"
STATE_MAX_AGE = 600
DEFAULT_PUBLIC_URL = "https://norex-bot-production.up.railway.app"


class VerificationError(Exception):
    pass


class OAuthAuthorizationExpired(VerificationError):
    pass


class DiscordVerification:
    DEFAULT_GUILD_ID = 0
    DEFAULT_ROLE_ID = 1580212943415672832

    def __init__(
        self,
        bot: Any,
        database_path: Path,
        *,
        legacy_database_path: Path | None = None,
    ) -> None:
        self.bot = bot
        self.database_path = database_path
        self.legacy_database_path = legacy_database_path
        self.public_url = os.getenv(
            "VERIFICATION_PUBLIC_URL", DEFAULT_PUBLIC_URL
        ).strip().rstrip("/")
        self.client_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
        self.client_secret = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
        self.redirect_uri = os.getenv("DISCORD_OAUTH_REDIRECT_URI", "").strip()
        self.guild_id = self._read_snowflake("DISCORD_GUILD_ID")
        self.role_id = self._read_snowflake("VERIFIED_ROLE_ID")
        if self.role_id is None:
            self.role_id = self.DEFAULT_ROLE_ID
        self.state_secret = os.getenv("DISCORD_OAUTH_STATE_SECRET", "")
        self.encryption_key = os.getenv("DISCORD_OAUTH_ENCRYPTION_KEY", "")
        try:
            self.fernet = Fernet(self.encryption_key.encode("ascii"))
        except (ValueError, UnicodeEncodeError):
            self.fernet = None
        self._pull_lock = asyncio.Lock()
        self._runner: web.AppRunner | None = None
        self._configuration_error: str | None = None

    @staticmethod
    def _read_snowflake(name: str) -> int | None:
        value = os.getenv(name, "").strip()
        if not value.isdecimal():
            return None
        snowflake = int(value)
        return snowflake if snowflake > 0 else None

    def _validate_configuration(self) -> None:
        if self.guild_id is None:
            guild_ids = [
                guild.id
                for guild in getattr(self.bot, "guilds", ())
                if getattr(guild, "id", None)
            ]
            if guild_ids:
                self.guild_id = guild_ids[0]

        missing = [
            name
            for name, value in (
                ("DISCORD_CLIENT_ID", self.client_id),
                ("DISCORD_CLIENT_SECRET", self.client_secret),
                ("DISCORD_OAUTH_REDIRECT_URI", self.redirect_uri),
                ("DISCORD_OAUTH_STATE_SECRET", self.state_secret),
            )
            if not value
        ]
        if self.guild_id is None:
            missing.append("DISCORD_GUILD_ID")
        if self.role_id is None:
            missing.append("VERIFIED_ROLE_ID")
        if self.fernet is None:
            missing.append("DISCORD_OAUTH_ENCRYPTION_KEY (ungültiger Fernet-Key)")
        if len(self.state_secret) < 32:
            missing.append(
                "DISCORD_OAUTH_STATE_SECRET (mindestens 32 Zeichen)"
            )
        if missing:
            self._configuration_error = (
                "OAuth-Verifizierung nicht konfiguriert. Fehlende/ungültige "
                "Variablen: " + ", ".join(missing)
            )
            return
        if not self.redirect_uri.startswith("https://"):
            self._configuration_error = (
                "DISCORD_OAUTH_REDIRECT_URI muss eine HTTPS-URL sein."
            )
            return
        public_url = urlsplit(self.public_url)
        if (
            public_url.scheme != "https"
            or not public_url.hostname
            or public_url.hostname.endswith(".railway.internal")
        ):
            self._configuration_error = (
                "VERIFICATION_PUBLIC_URL muss eine öffentliche HTTPS-URL sein, "
                "keine interne Railway-Adresse."
            )
            return
        self._configuration_error = None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS verified_oauth_users (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    encrypted_refresh_token BLOB NOT NULL,
                    verified_at REAL NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS verification_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
        self._migrate_legacy_tokens()

    def _migrate_legacy_tokens(self) -> None:
        legacy_path = self.legacy_database_path
        if (
            legacy_path is None
            or not legacy_path.exists()
            or legacy_path.resolve() == self.database_path.resolve()
        ):
            return

        legacy_connection = sqlite3.connect(legacy_path, timeout=10)
        try:
            has_legacy_table = legacy_connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'verified_oauth_users'
                """
            ).fetchone()
            if has_legacy_table is None:
                return
            rows = legacy_connection.execute(
                """
                SELECT guild_id, user_id, encrypted_refresh_token, verified_at
                FROM verified_oauth_users
                """
            ).fetchall()
        finally:
            legacy_connection.close()

        if not rows:
            return
        with self._connect() as connection:
            connection.executemany(
                """
                INSERT OR IGNORE INTO verified_oauth_users
                    (guild_id, user_id, encrypted_refresh_token, verified_at)
                VALUES (?, ?, ?, ?)
                """,
                rows,
            )
        logger.info(
            "OAuth-Verifizierungstokens aus %s in die separate Datenbank migriert",
            legacy_path,
        )

    def get_panel_message_id(self) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM verification_state WHERE key = 'panel_message_id'"
            ).fetchone()
        return str(row["value"]) if row else None

    def set_panel_message_id(self, message_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO verification_state (key, value)
                VALUES ('panel_message_id', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(message_id),),
            )

    async def start(self) -> None:
        self.initialize()
        if self.guild_id is None:
            guild_ids = [
                guild.id
                for guild in getattr(self.bot, "guilds", ())
                if getattr(guild, "id", None)
            ]
            if guild_ids:
                self.guild_id = guild_ids[0]
                logger.info(
                    "Verify-Server-ID aus der aktiven Discord-Verbindung übernommen: %s",
                    self.guild_id,
                )
        self._validate_configuration()
        if self._configuration_error:
            logger.error("%s", self._configuration_error)

        self._runner = web.AppRunner(self.create_app(), access_log=None)
        await self._runner.setup()
        port = self._read_port()
        host = "0.0.0.0" if os.getenv("PORT") else "127.0.0.1"
        site = web.TCPSite(self._runner, host, port)
        await site.start()
        logger.info("Verifizierungs-Website hört auf %s:%s", host, port)

    def create_app(self) -> web.Application:
        app = web.Application(middlewares=[self._security_headers])
        app.router.add_get("/", self.home)
        app.router.add_get("/verify", self.begin_oauth)
        app.router.add_get("/oauth/callback", self.oauth_callback)
        app.router.add_get("/healthz", self.health)
        return app

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    @staticmethod
    def _read_port() -> int:
        raw_port = os.getenv("PORT", "8080")
        try:
            port = int(raw_port)
        except ValueError as error:
            raise RuntimeError("PORT muss eine gültige Portnummer sein.") from error
        if not 1 <= port <= 65535:
            raise RuntimeError("PORT muss zwischen 1 und 65535 liegen.")
        return port

    @web.middleware
    async def _security_headers(
        self, request: web.Request, handler: Any
    ) -> web.StreamResponse:
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; "
            "form-action https://discord.com; base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    def _page(self, title: str, message: str, *, error: bool = False) -> web.Response:
        color = "#fb7185" if error else "#34d399"
        safe_title = html.escape(title)
        safe_message = html.escape(message)
        body = f"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#101522">
  <title>{safe_title} · Nerox SMP</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
      padding: 24px; color: #eef2ff; background:
      radial-gradient(ellipse at 15% 10%, #27345d 0, transparent 42%),
      radial-gradient(ellipse at 85% 90%, #193c42 0, transparent 38%), #101522;
      font: 16px/1.6 system-ui, sans-serif; }}
    main {{ width: min(100%, 560px); padding: 38px; border: 1px solid #ffffff20;
      border-radius: 24px; background: #171d2bcc; box-shadow: 0 24px 80px #0006;
      backdrop-filter: blur(14px); }}
    .logo {{ font-size: 13px; letter-spacing: .16em; text-transform: uppercase;
      color: #a5b4fc; font-weight: 700; }}
    h1 {{ margin: 12px 0; font-size: clamp(30px, 6vw, 42px); line-height: 1.1; }}
    p {{ color: #c3cada; }}
    .message {{ margin: 24px 0; padding: 16px; border-left: 3px solid {color};
      border-radius: 8px; background: #ffffff0b; }}
    a.button {{ display: inline-block; margin-top: 12px; padding: 13px 20px;
      color: white; text-decoration: none; font-weight: 700; border-radius: 12px;
      background: linear-gradient(110deg, #5865f2, #7885ff); }}
    small {{ display: block; margin-top: 26px; color: #929cb1; }}
  </style>
</head>
<body><main>
  <div class="logo">Nerox SMP · Discord-Verifizierung</div>
  <h1>{safe_title}</h1>
  <div class="message">{safe_message}</div>
  <p>Der Bot bittet Discord um die Berechtigungen <strong>identify</strong> und
  <strong>guilds.join</strong>. Damit wird dein Discord-Konto erkannt und du
  kannst dem Nerox-SMP-Server beitreten. Zum späteren Zurückholen mit
  <code>/pull</code> speichert der Bot ein verschlüsseltes OAuth-Refresh-Token.
  Du kannst den Zugriff jederzeit in deinen Discord-Nutzereinstellungen unter
  <em>Autorisierte Apps</em> widerrufen.</p>
  <a class="button" href="/verify">Mit Discord verifizieren</a>
  <small>Es wird kein Discord-Passwort abgefragt. Die Anmeldung findet bei Discord statt.</small>
</main></body></html>"""
        return web.Response(text=body, content_type="text/html")

    async def home(self, request: web.Request) -> web.Response:
        if self._configuration_error:
            return self._page(
                "Verifizierung wird eingerichtet",
                "Die Website ist erreichbar, aber die OAuth-Variablen sind noch "
                "nicht vollständig in Railway gesetzt. Bitte versuche es später erneut.",
                error=True,
            )
        return self._page(
            "Willkommen",
            "Bestätige dein Discord-Konto sicher über Discord OAuth2 und erhalte "
            "anschließend automatisch die Nerox-SMP-Verifizierungsrolle.",
        )

    async def health(self, request: web.Request) -> web.Response:
        discord_connected = bool(self.bot and self.bot.is_ready())
        payload = {
            "status": "ok" if discord_connected else "starting",
            "discord_connected": discord_connected,
            "oauth_configured": self._configuration_error is None,
        }
        return web.json_response(
            payload,
            status=200 if discord_connected else 503,
        )

    def _state_signature(self, state: str) -> str:
        return hmac.new(
            self.state_secret.encode("utf-8"),
            state.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()

    async def begin_oauth(self, request: web.Request) -> web.Response:
        self._validate_configuration()
        if self._configuration_error:
            return self._page(
                "Verifizierung nicht bereit",
                self._configuration_error,
                error=True,
            )
        state = secrets.token_urlsafe(32)
        query = urlencode(
            {
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "response_type": "code",
                "scope": "identify guilds.join",
                "state": state,
                "prompt": "consent",
            }
        )
        response = web.HTTPFound(f"https://discord.com/oauth2/authorize?{query}")
        response.set_cookie(
            STATE_COOKIE,
            f"{state}.{self._state_signature(state)}",
            max_age=STATE_MAX_AGE,
            httponly=True,
            secure=True,
            samesite="Lax",
            path="/oauth/callback",
        )
        return response

    def _validate_state(self, request: web.Request, supplied_state: str) -> bool:
        cookie = request.cookies.get(STATE_COOKIE, "")
        try:
            cookie_state, signature = cookie.rsplit(".", 1)
        except ValueError:
            return False
        return (
            secrets.compare_digest(cookie_state, supplied_state)
            and secrets.compare_digest(signature, self._state_signature(cookie_state))
        )

    async def _exchange_code(self, code: str) -> dict[str, Any]:
        payload = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
        }
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{DISCORD_API}/oauth2/token", data=payload
            ) as response:
                if response.status != 200:
                    raise VerificationError(
                        f"Discord token exchange failed with HTTP {response.status}."
                    )
                result: dict[str, Any] = await response.json()
        if not result.get("access_token") or not result.get("refresh_token"):
            raise VerificationError(
                "Discord hat kein verwendbares Access- und Refresh-Token geliefert."
            )
        return result

    async def _get_oauth_user(self, access_token: str) -> dict[str, Any]:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"{DISCORD_API}/users/@me",
                headers={"Authorization": f"Bearer {access_token}"},
            ) as response:
                if response.status != 200:
                    raise VerificationError(
                        f"Discord user lookup failed with HTTP {response.status}."
                    )
                user: dict[str, Any] = await response.json()
        if not str(user.get("id", "")).isdecimal():
            raise VerificationError("Discord hat keine gültige Nutzer-ID geliefert.")
        return user

    async def _discord_bot_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        accepted: tuple[int, ...] = (200, 201, 204),
    ) -> None:
        bot_token = os.getenv("DISCORD_TOKEN", "").strip()
        if not bot_token:
            raise VerificationError("DISCORD_TOKEN ist auf Railway nicht gesetzt.")
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method,
                f"{DISCORD_API}{path}",
                headers={"Authorization": f"Bot {bot_token}"},
                json=json_body,
            ) as response:
                if response.status not in accepted:
                    logger.error(
                        "Discord API %s %s antwortete mit HTTP %s",
                        method,
                        path,
                        response.status,
                    )
                    raise VerificationError(
                        f"Discord hat die Aktion abgelehnt (HTTP {response.status}). "
                        "Prüfe Bot-Mitgliedschaft, Manage-Roles-Recht und Rollenrang."
                    )

    def save_refresh_token(
        self, guild_id: int, user_id: int, refresh_token: str
    ) -> None:
        if self.fernet is None:
            raise VerificationError("DISCORD_OAUTH_ENCRYPTION_KEY ist ungültig.")
        encrypted = self.fernet.encrypt(refresh_token.encode("utf-8"))
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO verified_oauth_users
                    (guild_id, user_id, encrypted_refresh_token, verified_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    encrypted_refresh_token = excluded.encrypted_refresh_token,
                    verified_at = excluded.verified_at
                """,
                (guild_id, user_id, encrypted, time.time()),
            )

    def get_refresh_token(self, guild_id: int, user_id: int) -> str | None:
        if self.fernet is None:
            raise VerificationError("DISCORD_OAUTH_ENCRYPTION_KEY ist ungültig.")
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT encrypted_refresh_token FROM verified_oauth_users
                WHERE guild_id = ? AND user_id = ?
                """,
                (guild_id, user_id),
            ).fetchone()
        if row is None:
            return None
        try:
            return self.fernet.decrypt(bytes(row["encrypted_refresh_token"])).decode(
                "utf-8"
            )
        except (InvalidToken, UnicodeDecodeError) as error:
            raise VerificationError(
                "Das gespeicherte OAuth-Token kann nicht entschlüsselt werden. "
                "Prüfe, ob DISCORD_OAUTH_ENCRYPTION_KEY seit der Verifizierung "
                "geändert wurde."
            ) from error

    def delete_refresh_token(self, guild_id: int, user_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM verified_oauth_users WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )

    async def _refresh_access_token(self, refresh_token: str) -> dict[str, Any]:
        payload = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{DISCORD_API}/oauth2/token", data=payload
            ) as response:
                if response.status != 200:
                    error_type = (
                        OAuthAuthorizationExpired
                        if response.status in {400, 401}
                        else VerificationError
                    )
                    raise error_type(
                        "Discord konnte das gespeicherte OAuth-Token nicht "
                        f"erneuern (HTTP {response.status}). Die Person muss "
                        "die Verifizierung erneut bestätigen."
                    )
                result: dict[str, Any] = await response.json()
        if not result.get("access_token"):
            raise VerificationError("Discord lieferte kein erneuertes Access-Token.")
        return result

    async def pull_member(self, guild_id: int, user_id: int) -> str:
        self._validate_configuration()
        if self._configuration_error:
            raise VerificationError(self._configuration_error)
        if guild_id != self.guild_id:
            raise VerificationError("Dieser Befehl gilt nicht für diesen Server.")
        async with self._pull_lock:
            refresh_token = self.get_refresh_token(guild_id, user_id)
            if refresh_token is None:
                raise VerificationError(
                    "Für diese Person gibt es keine gespeicherte Zustimmung. "
                    "Sie muss sich zuerst auf der Verifizierungs-Website anmelden."
                )
            try:
                tokens = await self._refresh_access_token(refresh_token)
            except OAuthAuthorizationExpired:
                self.delete_refresh_token(guild_id, user_id)
                raise
            rotated_refresh = tokens.get("refresh_token", refresh_token)
            self.save_refresh_token(guild_id, user_id, rotated_refresh)
            await self._discord_bot_request(
                "PUT",
                f"/guilds/{guild_id}/members/{user_id}",
                json_body={"access_token": tokens["access_token"]},
            )
            await self._discord_bot_request(
                "PUT",
                f"/guilds/{guild_id}/members/{user_id}/roles/{self.role_id}",
            )
        return "Mitglied wurde dem Server hinzugefügt und die Verify-Rolle wurde vergeben."

    async def oauth_callback(self, request: web.Request) -> web.Response:
        self._validate_configuration()
        if self._configuration_error:
            return self._page(
                "Verifizierung nicht bereit",
                self._configuration_error,
                error=True,
            )
        supplied_state = request.query.get("state", "")
        if not supplied_state or not self._validate_state(request, supplied_state):
            response = self._page(
                "Sitzung abgelaufen",
                "Die OAuth-Sitzung ist ungültig oder abgelaufen. Starte die "
                "Verifizierung bitte erneut.",
                error=True,
            )
            response.del_cookie(STATE_COOKIE, path="/oauth/callback")
            return response
        if request.query.get("error"):
            response = self._page(
                "Verifizierung abgebrochen",
                "Discord hat die Anmeldung abgebrochen oder die Berechtigungen "
                "wurden nicht erteilt.",
                error=True,
            )
            response.del_cookie(STATE_COOKIE, path="/oauth/callback")
            return response
        code = request.query.get("code", "")
        if not code:
            return self._page(
                "Verifizierung fehlgeschlagen",
                "Discord hat keinen Autorisierungscode geliefert.",
                error=True,
            )

        try:
            tokens = await self._exchange_code(code)
            user = await self._get_oauth_user(tokens["access_token"])
            user_id = int(user["id"])
            self.save_refresh_token(
                int(self.guild_id), user_id, tokens["refresh_token"]
            )
            await self._discord_bot_request(
                "PUT",
                f"/guilds/{self.guild_id}/members/{user_id}",
                json_body={"access_token": tokens["access_token"]},
            )
            await self._discord_bot_request(
                "PUT",
                f"/guilds/{self.guild_id}/members/{user_id}/roles/{self.role_id}",
            )
        except (VerificationError, aiohttp.ClientError, sqlite3.Error) as error:
            logger.exception("Discord OAuth verification failed")
            response = self._page(
                "Verifizierung fehlgeschlagen",
                str(error),
                error=True,
            )
        else:
            logger.info("Discord account %s completed OAuth verification", user_id)
            response = self._page(
                "Verifizierung abgeschlossen",
                "Dein Discord-Konto wurde bestätigt, du wurdest dem Nerox-SMP-Server "
                "hinzugefügt und die Verify-Rolle wurde vergeben.",
            )
        response.del_cookie(STATE_COOKIE, path="/oauth/callback")
        return response
