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

    def _page(
        self,
        title: str,
        message: str,
        *,
        error: bool = False,
        verified: bool = False,
    ) -> web.Response:
        safe_title = html.escape(title)
        safe_message = html.escape(message)
        status_label = "Aktion erforderlich" if error else "Sicherer Zugang"
        status_class = "error" if error else "success"
        button_label = (
            "Zur Startseite"
            if verified
            else "Erneut versuchen"
            if error
            else "Mit Discord fortfahren"
        )
        button_href = "/" if verified else "/verify"
        body = f"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#070707">
  <meta name="color-scheme" content="dark">
  <meta name="description" content="Sichere Discord-Verifizierung für Nerox SMP.">
  <title>{safe_title} · Nerox SMP</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #070707;
      --panel: rgba(18, 18, 18, .92);
      --line: rgba(255, 255, 255, .09);
      --muted: #999999;
      --text: #f5f5f5;
      --accent: #ededed;
      --accent-2: #bdbdbd;
      --danger: #d0d0d0;
    }}
    *, *::before, *::after {{ box-sizing: border-box; }}
    html {{ min-width: 320px; background: var(--bg); }}
    body {{
      margin: 0;
      min-height: 100vh;
      overflow-x: hidden;
      color: var(--text);
      background:
        radial-gradient(ellipse at 14% 12%, rgba(255, 255, 255, .045), transparent 34rem),
        radial-gradient(ellipse at 89% 78%, rgba(255, 255, 255, .025), transparent 38rem),
        var(--bg);
      font: 15px/1.65 Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      -webkit-font-smoothing: antialiased;
    }}
    body::before {{
      position: fixed;
      z-index: 0;
      inset: 0;
      pointer-events: none;
      content: "";
      opacity: .16;
      background-image: linear-gradient(rgba(255,255,255,.025) 1px, transparent 1px),
        linear-gradient(90deg, rgba(255,255,255,.025) 1px, transparent 1px);
      background-size: 64px 64px;
      mask-image: linear-gradient(to bottom, black, transparent 88%);
    }}
    .ambient {{
      position: fixed;
      z-index: 0;
      width: 28rem;
      aspect-ratio: 1;
      border-radius: 50%;
      filter: blur(110px);
      opacity: .13;
      pointer-events: none;
      animation: drift 16s ease-in-out infinite alternate;
    }}
    .ambient-one {{ top: -17rem; left: -12rem; background: #bdbdbd; }}
    .ambient-two {{ right: -17rem; bottom: -19rem; background: #777777; animation-delay: -7s; }}
    .shell {{
      position: relative;
      z-index: 1;
      width: min(100% - 40px, 1120px);
      min-height: 100vh;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
    }}
    .topbar {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      min-height: 92px;
      border-bottom: 1px solid var(--line);
      animation: fade-in .7s ease both;
    }}
    .brand {{ display: inline-flex; align-items: center; gap: 12px; color: var(--text); text-decoration: none; }}
    .brand-mark {{
      display: grid;
      width: 38px;
      height: 38px;
      place-items: center;
      border: 1px solid rgba(255,255,255,.24);
      border-radius: 12px;
      color: var(--accent);
      background: linear-gradient(145deg, rgba(255,255,255,.12), rgba(255,255,255,.025));
      box-shadow: inset 0 1px rgba(255,255,255,.12), 0 0 26px rgba(255,255,255,.06);
      font-size: 18px;
      font-weight: 850;
      letter-spacing: -.08em;
    }}
    .brand-name {{ display: block; font-size: 13px; font-weight: 780; letter-spacing: .13em; }}
    .brand-caption {{ display: block; margin-top: 1px; color: var(--muted); font-size: 10px; letter-spacing: .16em; text-transform: uppercase; }}
    .top-note {{ display: inline-flex; align-items: center; gap: 9px; color: #b8b8b8; font-size: 11px; letter-spacing: .12em; text-transform: uppercase; }}
    .top-note::before {{ width: 7px; height: 7px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 12px rgba(255,255,255,.42); content: ""; }}
    main {{
      flex: 1;
      display: grid;
      grid-template-columns: minmax(0, 1.18fr) minmax(290px, .82fr);
      align-items: center;
      gap: clamp(34px, 7vw, 100px);
      padding: 74px 0 88px;
    }}
    .intro {{ animation: rise-in .75s cubic-bezier(.2,.7,.2,1) .08s both; }}
    .eyebrow {{ display: flex; align-items: center; gap: 11px; color: var(--accent); font-size: 11px; font-weight: 750; letter-spacing: .2em; text-transform: uppercase; }}
    .eyebrow::before {{ width: 25px; height: 1px; background: var(--accent); content: ""; }}
    h1 {{
      max-width: 690px;
      margin: 22px 0 19px;
      font-size: clamp(42px, 6.5vw, 76px);
      font-weight: 760;
      letter-spacing: -.065em;
      line-height: .99;
      text-wrap: balance;
    }}
    h1 span {{ color: var(--accent); }}
    .lead {{ max-width: 560px; margin: 0; color: #b0b0b0; font-size: clamp(15px, 1.7vw, 18px); line-height: 1.75; }}
    .status {{
      display: flex;
      align-items: flex-start;
      gap: 13px;
      margin-top: 31px;
      padding: 17px 18px;
      border: 1px solid var(--line);
      border-left: 2px solid var(--accent);
      border-radius: 14px;
      background: linear-gradient(110deg, rgba(255,255,255,.045), rgba(255,255,255,.015));
      color: #c7c7c7;
      font-size: 13px;
      overflow-wrap: anywhere;
    }}
    .status.error {{ border-left-color: var(--danger); }}
    .status-icon {{ flex: 0 0 auto; color: var(--accent); font-size: 15px; line-height: 1.5; }}
    .status.error .status-icon {{ color: var(--danger); }}
    .status-label {{ display: block; margin-bottom: 3px; color: var(--text); font-size: 11px; font-weight: 760; letter-spacing: .12em; text-transform: uppercase; }}
    .actions {{ display: flex; flex-wrap: wrap; align-items: center; gap: 16px; margin-top: 27px; }}
    a.button {{
      position: relative;
      display: inline-flex;
      min-height: 52px;
      align-items: center;
      justify-content: center;
      gap: 13px;
      padding: 0 22px;
      overflow: hidden;
      border: 1px solid rgba(255,255,255,.72);
      border-radius: 12px;
      color: #101010;
      background: linear-gradient(115deg, #f3f3f3, #c9c9c9 58%, #ffffff);
      box-shadow: 0 8px 30px rgba(255,255,255,.09), inset 0 1px rgba(255,255,255,.56);
      text-decoration: none;
      font-size: 13px;
      font-weight: 800;
      transition: transform .2s ease, box-shadow .2s ease, filter .2s ease;
    }}
    a.button::after {{ position: absolute; inset: -50% auto -50% -35%; width: 22%; transform: rotate(20deg); background: rgba(255,255,255,.5); content: ""; transition: left .55s ease; }}
    a.button:hover {{ transform: translateY(-2px); box-shadow: 0 13px 36px rgba(255,255,255,.16), inset 0 1px rgba(255,255,255,.56); filter: brightness(1.04); }}
    a.button:hover::after {{ left: 120%; }}
    a.button:active {{ transform: translateY(0); }}
    a.button:focus-visible {{ outline: 3px solid #fff; outline-offset: 4px; }}
    .arrow {{ font-size: 18px; line-height: 1; }}
    .privacy {{ color: #909090; font-size: 11px; }}
    .privacy strong {{ color: #c7c7c7; font-weight: 650; }}
    .secure-card {{
      position: relative;
      padding: clamp(24px, 3vw, 35px);
      overflow: hidden;
      border: 1px solid rgba(255,255,255,.11);
      border-radius: 22px;
      background:
        linear-gradient(145deg, rgba(255,255,255,.055), transparent 46%),
        var(--panel);
      box-shadow: 0 30px 100px rgba(0,0,0,.42), inset 0 1px rgba(255,255,255,.055);
      backdrop-filter: blur(18px);
      animation: rise-in .8s cubic-bezier(.2,.7,.2,1) .22s both;
    }}
    .secure-card::before {{ position: absolute; top: -100px; right: -90px; width: 220px; height: 220px; border: 1px solid rgba(255,255,255,.10); border-radius: 50%; box-shadow: 0 0 0 22px rgba(255,255,255,.018), 0 0 0 46px rgba(255,255,255,.014); content: ""; }}
    .card-head {{ position: relative; display: flex; align-items: center; justify-content: space-between; gap: 16px; padding-bottom: 22px; border-bottom: 1px solid var(--line); }}
    .card-title {{ color: #e9e9e9; font-size: 12px; font-weight: 760; letter-spacing: .13em; text-transform: uppercase; }}
    .secure-pill {{ display: inline-flex; align-items: center; gap: 7px; padding: 6px 9px; border: 1px solid rgba(255,255,255,.18); border-radius: 99px; color: var(--accent); background: rgba(255,255,255,.045); font-size: 9px; font-weight: 720; letter-spacing: .1em; text-transform: uppercase; }}
    .secure-pill::before {{ width: 5px; height: 5px; border-radius: 50%; background: currentColor; box-shadow: 0 0 8px currentColor; content: ""; }}
    .steps {{ position: relative; display: grid; gap: 0; margin-top: 11px; }}
    .steps::before {{ position: absolute; top: 27px; bottom: 28px; left: 16px; width: 1px; background: linear-gradient(var(--accent), rgba(255,255,255,.12)); content: ""; }}
    .step {{ position: relative; display: grid; grid-template-columns: 33px 1fr; gap: 14px; padding: 17px 0; }}
    .step-number {{ z-index: 1; display: grid; width: 33px; height: 33px; place-items: center; border: 1px solid rgba(255,255,255,.20); border-radius: 10px; color: var(--accent); background: #151515; font-size: 10px; font-weight: 800; }}
    .step h2 {{ margin: 1px 0 4px; font-size: 13px; font-weight: 700; letter-spacing: -.01em; }}
    .step p {{ margin: 0; color: var(--muted); font-size: 11px; line-height: 1.6; }}
    .card-foot {{ display: flex; align-items: center; gap: 10px; margin-top: 10px; padding-top: 19px; border-top: 1px solid var(--line); color: #888888; font-size: 10px; }}
    .lock {{ display: grid; width: 27px; height: 27px; place-items: center; border-radius: 8px; color: var(--accent); background: rgba(255,255,255,.07); font-size: 13px; }}
    footer {{ display: flex; justify-content: space-between; gap: 16px; padding: 21px 0 25px; border-top: 1px solid var(--line); color: #7b7b7b; font-size: 10px; letter-spacing: .06em; animation: fade-in .8s ease .4s both; }}
    footer span:last-child {{ color: #999999; }}
    @keyframes rise-in {{ from {{ opacity: 0; transform: translateY(18px); }} to {{ opacity: 1; transform: translateY(0); }} }}
    @keyframes fade-in {{ from {{ opacity: 0; }} to {{ opacity: 1; }} }}
    @keyframes drift {{ from {{ transform: translate3d(-2%, -1%, 0) scale(.92); }} to {{ transform: translate3d(5%, 4%, 0) scale(1.08); }} }}
    @media (max-width: 760px) {{
      .shell {{ width: min(100% - 32px, 560px); }}
      .topbar {{ min-height: 76px; }}
      main {{ grid-template-columns: 1fr; gap: 38px; padding: 54px 0 55px; }}
      h1 {{ font-size: clamp(43px, 12vw, 66px); }}
      .secure-card {{ max-width: 520px; }}
      footer {{ flex-wrap: wrap; }}
    }}
    @media (max-width: 420px) {{
      .top-note {{ font-size: 9px; letter-spacing: .07em; }}
      .brand-caption {{ font-size: 8px; }}
      .actions {{ align-items: flex-start; flex-direction: column; }}
      a.button {{ width: 100%; }}
    }}
    @media (prefers-reduced-motion: reduce) {{
      *, *::before, *::after {{ scroll-behavior: auto !important; animation-duration: .01ms !important; animation-iteration-count: 1 !important; transition-duration: .01ms !important; }}
    }}
  </style>
</head>
<body>
  <div class="ambient ambient-one" aria-hidden="true"></div>
  <div class="ambient ambient-two" aria-hidden="true"></div>
  <div class="shell">
    <header class="topbar">
      <a class="brand" href="/" aria-label="Nerox SMP Startseite">
        <span class="brand-mark" aria-hidden="true">N</span>
        <span><span class="brand-name">NEROX SMP</span><span class="brand-caption">Community gateway</span></span>
      </a>
      <div class="top-note">Discord verification</div>
    </header>
    <main>
      <section class="intro" aria-labelledby="page-title">
        <div class="eyebrow">NEROX SMP <span aria-hidden="true">/</span> VERIFY</div>
        <h1 id="page-title">{safe_title}<span>.</span></h1>
        <p class="lead">Dein Zugang zum Nerox-SMP-Server. Schnell bestätigt, sicher über Discord und ohne dein Passwort mit uns zu teilen.</p>
        <div class="status {status_class}" role="{'alert' if error else 'status'}">
          <span class="status-icon" aria-hidden="true">{'!' if error else '✓'}</span>
          <span><span class="status-label">{status_label}</span>{safe_message}</span>
        </div>
        <div class="actions">
          <a class="button" href="{button_href}">{button_label}<span class="arrow" aria-hidden="true">↗</span></a>
          <div class="privacy"><strong>Privat &amp; geschützt</strong><br>Authentifizierung direkt bei Discord</div>
        </div>
      </section>
      <aside class="secure-card" aria-label="Ablauf der Verifizierung">
        <div class="card-head">
          <div class="card-title">Dein sicherer Zugang</div>
          <div class="secure-pill">Protected</div>
        </div>
        <div class="steps">
          <div class="step">
            <div class="step-number">01</div>
            <div><h2>Bei Discord anmelden</h2><p>Die Anmeldung findet ausschließlich auf der offiziellen Discord-Seite statt.</p></div>
          </div>
          <div class="step">
            <div class="step-number">02</div>
            <div><h2>Zugriff bestätigen</h2><p>Prüfe die angezeigten Berechtigungen und erteile deine Zustimmung.</p></div>
          </div>
          <div class="step">
            <div class="step-number">03</div>
            <div><h2>Server betreten</h2><p>Dein Discord-Konto wird hinzugefügt und erhält die Verify-Rolle.</p></div>
          </div>
        </div>
        <div class="card-foot"><span class="lock" aria-hidden="true">⌑</span><span>Kein Passwort für Nerox SMP. Zugriff jederzeit widerrufbar.</span></div>
      </aside>
    </main>
    <footer><span>© Nerox SMP · Community access</span><span>SECURE DISCORD OAUTH2</span></footer>
  </div>
</body></html>"""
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
                verified=True,
            )
        response.del_cookie(STATE_COOKIE, path="/oauth/callback")
        return response
