import asyncio
import json
import sys
import time
import logging
import os
import threading
import traceback

import javascript
from javascript import require, On, config

from core.colors import Color
from core.config import ServerConfig, SettingsConfig, AccountConfig


# ---- keeping the bot connected -------------------------------------------------------
# The bot is rebuilt from scratch every time it disconnects (a new manager, a new
# mineflayer bot), so what has to survive a restart lives here, not on the manager.
#
#  * Only one restart runs at a time (a kick fires "kicked" AND "end", and the
#    watchdog below can notice at the same moment).
#  * A session that never got going, or ended within MIN_GOOD_SESSION seconds, counts as
#    a failure; each failure in a row doubles the wait before the next login
#    (5s, 10s, 20s ... 5 minutes). Logging in again at once, over and over, is what makes
#    Hypixel answer "Connection throttled" and keeps the bot out for longer.
#  * It never gives up: a ban or a bad login is retried every 5 minutes, so the bot comes
#    back by itself once the problem is gone.
_restart_lock = threading.Lock()
_health = {"failures": 0}
MIN_GOOD_SESSION = 120     # seconds online for a session to count as healthy
BACKOFF_FIRST = 5
BACKOFF_MAX = 300
STARTUP_LIMIT = 240        # a login that takes longer than this is stuck: start over
WATCHDOG_EVERY = 30
# The bot is a Python program talking to a Node helper (the part that really talks to Minecraft).
# That helper can hang or die without Minecraft saying anything: no "end", no "kicked", so
# the bot keeps believing it is online while every chat() times out. Seen for real: a bridge
# that sat like that until someone ran `docker restart`. Two ways of noticing, then starting over:
CHAT_TIMEOUT_LIMIT = 3     # chat() timeouts in a row
PROBE_TIMEOUT = 12         # seconds for a read of a plain property of the bot, instant when it is healthy
PROBE_FAILURES_LIMIT = 2   # failed probes in a row (the watchdog probes every WATCHDOG_EVERY seconds)
# Last resort, when nothing above brings the bot back: leave the program, so that Docker
# (restart: unless-stopped) starts it fresh, which is what restarting it by hand did.
GIVE_UP_AFTER = 900        # seconds with no logged-in bot


def _in_thread(fn, *args):
    """Run a restart without blocking the caller: a restart waits out its backoff and may keep
    retrying for a long time, and the watchdog must keep ticking meanwhile."""
    threading.Thread(target=fn, args=args, daemon=True, name="minecraft-restart").start()


def _hard_exit(code: int):
    sys.stdout.flush()
    os._exit(code)


def backoff_seconds(failures: int) -> int:
    return min(BACKOFF_FIRST * (2 ** max(0, failures)), BACKOFF_MAX)


def restart_in_progress() -> bool:
    return _restart_lock.locked()


def ensure_bot(client, initial: bool = False):
    """Block until a Minecraft bot has been created, retrying with backoff. Safe to call
    from any thread, and again while a restart is already running (it returns at once).
    Returns the new manager, or None if another restart is already doing it.
    initial=True: the first login after starting up does not wait first."""
    if not _restart_lock.acquire(blocking=False):
        return None
    try:
        while True:
            # the session that just failed is already counted, so the first retry waits BACKOFF_FIRST
            delay = 0 if initial else backoff_seconds(max(0, _health["failures"] - 1))
            initial = False
            if delay:
                print(f"{Color.GREEN}Minecraft{Color.RESET} > Logging in again in {delay}s "
                      f"({_health['failures']} failed attempts in a row)...")
                time.sleep(delay)
            try:
                return MinecraftBotManager.createbot(client)
            except Exception as e:
                _health["failures"] += 1
                print(f"{Color.GREEN}Minecraft{Color.RESET} > Could not start the bot: {e}")
                traceback.print_exc()
                client.mineflayer_bot = None
                try:
                    javascript.terminate()
                except Exception:
                    pass
    finally:
        _restart_lock.release()


class MinecraftBotManager:
    def __init__(self, client, bot):
        self.client = client
        self.bot = bot
        self.wait_response = False
        self.buffer_start = 0
        self.message_buffer = []
        self.auto_restart = True
        self._online = False
        self._starting = False
        self._stopped = False          # stop() has run: ignore any late events from this bot
        self.created_at = time.time()
        self.online_since = None
        self._chat_timeouts = 0        # chat() timeouts in a row
        self._probe_failures = 0       # failed watchdog probes in a row
        if SettingsConfig.printChat:
            print(f"{Color.GREEN}Minecraft{Color.RESET} > {Color.YELLOW}[WARNING]{Color.RESET} Chat logging is enabled!")

    def is_ready(self):
        return self._online and not self._starting

    def is_online(self):
        return self._online

    def is_starting(self):
        return self._starting

    def status(self) -> dict:
        """What the "status" request answers: enough to tell logged in, logging in, and down apart."""
        if self._online:
            return {"online": True, "state": "online", "online_for": int(time.time() - (self.online_since or self.created_at)),
                    "failures": _health["failures"], "chat_failures": self._chat_timeouts}
        return {"online": False, "state": "starting" if self._starting or not self._stopped else "offline",
                "starting_for": int(time.time() - self.created_at), "failures": _health["failures"]}

    def session_ended(self):
        """Count this session as healthy or failed, which sets how long the next login waits."""
        if self.online_since is not None and time.time() - self.online_since >= MIN_GOOD_SESSION:
            _health["failures"] = 0
        else:
            _health["failures"] += 1

    async def chat(self, message):
        try:
            await asyncio.wait_for(
                self.client.loop.run_in_executor(None, self.bot.chat, message),
                timeout=15,
            )
        except asyncio.TimeoutError:
            self._chat_timed_out()
        except Exception as e:
            if "Timed out accessing 'chat'" in str(e) or ("Timed out" in str(e) and "chat" in str(e)):
                self._chat_timed_out()
            else:
                raise
        else:
            self._chat_timeouts = 0

    def _chat_timed_out(self):
        print(f"{Color.GREEN}Minecraft{Color.RESET} > chat() timed out - message may not have been sent")
        self._chat_timeouts += 1
        if self._chat_timeouts >= CHAT_TIMEOUT_LIMIT and not self._stopped:
            print(f"{Color.GREEN}Minecraft{Color.RESET} > chat() has timed out {self._chat_timeouts} times in a row: "
                  "the link to Minecraft is not answering, starting over")
            # stop() waits for the new login, so not on the event loop
            _in_thread(self.stop, True)

    async def responds(self, timeout: float = PROBE_TIMEOUT) -> bool:
        """Is the Node side still answering? Reads a plain property of the bot: instant while
        the link works, and raises or times out when it is dead."""
        try:
            await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, lambda: self.bot.username), timeout)
            return True
        except Exception:
            return False

    def stop(self, restart: bool = True):
        # A kick fires both "kicked" and "end", and the watchdog may also be here: only the
        # first call does anything.
        if self._stopped:
            return
        self._stopped = True
        print(f"{Color.GREEN}Minecraft{Color.RESET} > Stopping bot...")
        # idk why but bot.quit() literally never works
        # so skip it and force terminate the js environment
        self._starting = restart
        self._online = False
        self.session_ended()
        # Clear reference so Redis knows bot is offline during restart
        if self.client.mineflayer_bot is self:
            self.client.mineflayer_bot = None
        try:
            javascript.terminate()
        except Exception as e:
            print(f"{Color.GREEN}Minecraft{Color.RESET} > Error while stopping: {e}")
        if restart:
            ensure_bot(self.client)

    def send_to_discord(self, message):
        if SettingsConfig.printChat:
            print(f"{Color.GREEN}Minecraft{Color.RESET} > Dispatching to Discord")
        asyncio.run_coroutine_threadsafe(self.client.send_discord_message(message), self.client.loop)

    def oncommands(self):
        message_buffer = []

        @javascript.On(self.bot, "spawn")
        def login():
            if self._stopped:
                return
            if not self._online:
                self.online_since = time.time()
                self.send_to_discord("Bot Online\n" + "\n".join(self.client.startup_messages))
                print(f"{Color.GREEN}Minecraft{Color.RESET} > Bot is logged in as", self.bot.username)
            self._online = True
            self.client.dispatch("minecraft_ready")
            time.sleep(3)
            try:
                self.bot.chat("/limbo")
            except Exception as e:
                print(f"{Color.GREEN}Minecraft{Color.RESET} > Could not send /limbo: {e}")

        @javascript.On(self.bot, "end")
        def end(reason):
            if self._stopped:
                return
            print(f"{Color.GREEN}Minecraft{Color.RESET} > Bot offline: {reason}")
            self.send_to_discord("Bot Offline")
            self.client.dispatch("minecraft_disconnected")
            self.stop(self.auto_restart)

        @javascript.On(self.bot, "kicked")
        def kicked(reason, loggedIn):
            if self._stopped:
                return
            if isinstance(reason, str):
                try:
                    reason = json.loads(reason)
                except Exception:
                    reason_text = reason
                else:
                    reason_text = reason.get("text", "") + "".join([e.get("text", "") for e in reason.get("extra", [])])
            else:
                reason_text = reason.get("text", "") + "".join([e.get("text", "") for e in reason.get("extra", [])])
            print(f"{Color.GREEN}Minecraft{Color.RESET} > Bot kicked: {reason_text}")
            self.client.dispatch("minecraft_disconnected")
            lowered = str(reason_text).lower()
            if "throttled" in lowered or "too fast" in lowered:
                # Hypixel is rate limiting logins: wait it out instead of knocking again.
                _health["failures"] = max(_health["failures"], 4)
            elif "ban" in lowered:
                _health["failures"] = max(_health["failures"], 6)
            if loggedIn:
                self.send_to_discord("Bot kicked from the server. Logging back in...")
            else:
                # This used to stop the bot for good ("kicked before logging in"): a throttled
                # login or a hiccup at Hypixel left it offline until someone restarted it.
                self.send_to_discord(f"Bot kicked before logging in to the server ({str(reason_text)[:150]}). Will keep trying.")
            self.stop(True)

        @javascript.On(self.bot, "error")
        def error(reason):
            print(reason)
            self.client.dispatch("minecraft_error")
            # A failed login (Microsoft sign-in, Hypixel unreachable) raises "error" and may never
            # raise "end": make sure the bot is started over rather than left half-built.
            if not self._online and not self._stopped:
                text = str(reason)
                if any(word in text for word in ("ECONNREFUSED", "ETIMEDOUT", "ENOTFOUND", "ECONNRESET", "EAI_AGAIN", "getaddrinfo", "authenticate", "Failed to obtain profile", "socketClosed")):
                    print(f"{Color.GREEN}Minecraft{Color.RESET} > Login failed, starting over")
                    self.stop(True)

        @javascript.On(self.bot, "messagestr")
        def chat(message, _, raw_message, *args):
            if self.bot.username is None:
                pass
            else:
                if SettingsConfig.printChat:
                    print(f"{Color.GREEN}Minecraft{Color.RESET} > Chat: {message}")
                username = self.bot.username
                if not isinstance(username, str):
                    try:
                        username = "".join(username)
                    except Exception:
                        username = str(username)
                if message.startswith("Guild > " + username) or message.startswith(
                        "Officer > " + username
                ):
                    return
                if message.startswith("Guild >") or message.startswith("Officer >"):
                    self.send_to_discord(message)
                    return

                if "Unknown command" in message:
                    self.send_to_discord(message)
                elif "Click here to accept or type /guild accept " in message:
                    self.send_to_discord(message)
                elif " is already in another guild!" in message or \
                        ("You invited" in message and "to your guild. They have 5 minutes to accept." in message) or \
                        "You sent an offline invite to " in message or \
                        " joined the guild!" in message or \
                        " left the guild!" in message or \
                        " was promoted from " in message or \
                        " was demoted from " in message or \
                        " was kicked from the guild!" in message or \
                        " was kicked from the guild by " in message or \
                        "You cannot invite this player to your guild!" in message or \
                        "Disabled guild join/leave notifications!" in message or \
                        "Enabled guild join/leave notifications!" in message or \
                        "You cannot say the same message twice!" in message or \
                        "You don't have access to the officer chat!" in message or \
                        "Your guild is full!" in message or \
                        "is already in your guild!" in message or \
                        ("has muted" in message and "for" in message) or \
                        "has unmuted" in message or \
                        "You're currently guild muted" in message or \
                        "Guild Log" in message or \
                        ("You've already invited" in message and "to your guild! Wait for them to accept!" in message) or \
                        " has requested to join the guild!" in message.lower() or \
                        "Your mute will expire in " in message or \
                        "Mute ID: " in message or \
                        "No one earned guild experience on" in message or \
                        "We blocked your comment" in message:
                    # Guild log is sent as one fat message
                    self.send_to_discord(message)
                else:
                    # large block messages, these should never conflict with above I think
                    # Drop a stale buffer that was never properly closed, otherwise the
                    # opening dashes of the next block get consumed as its "close".
                    if self.wait_response and (time.time() - self.buffer_start) > 10:
                        if SettingsConfig.printChat:
                            print(f"{Color.GREEN}Minecraft{Color.RESET} > Stale chat buffer timed out, discarding")
                        self.wait_response = False
                        message_buffer.clear()
                    if self.wait_response and (message.startswith("----------") or message.endswith("----------")):
                        if SettingsConfig.printChat:
                            print(f"{Color.GREEN}Minecraft{Color.RESET} > End of chat buffer")
                        self.wait_response = False
                        text = "\n".join(message_buffer)
                        if (
                                "Guild Name: " in text or
                                "Top Guild Experience" in text or
                            "No one earned guild experience on" in text or
                                "Created: " in text
                        ):
                            self.send_to_discord(text)
                        else:
                            if SettingsConfig.printChat:
                                print(f"{Color.GREEN}Minecraft{Color.RESET} > No useful text found, discarding")
                        message_buffer.clear()
                    elif message.startswith("-----") and message.endswith("-----") and not self.wait_response:
                        self.wait_response = True
                        self.buffer_start = time.time()
                        if SettingsConfig.printChat:
                            print(f"{Color.GREEN}Minecraft{Color.RESET} > Buffering chat...")
                    if self.wait_response:
                        message_buffer.append(message)
                        return

    def send_minecraft_message(self, discord, message, type):
        if type == "General":
            message_text = f"/gchat {discord}: {message}"
            message_text = message_text[:256]
            self.bot.chat(message_text)
        if type == "Officer":
            message_text = f"/ochat {discord}: {message}"
            message_text = message_text[:256]
            self.bot.chat(message_text)

    def send_minecraft_command(self, message):
        message = message.replace("!o ", "/")
        self.bot.chat(message)

    @classmethod
    def createbot(cls, client):
        """One attempt at logging the bot in. Raises if it can't; use ensure_bot() to keep trying."""
        javascript.init()
        mineflayer = javascript.require("mineflayer")
        print(f"{Color.GREEN}Minecraft{Color.RESET} > Creating the bot...")
        bot = mineflayer.createBot(
            {
                "host": ServerConfig.host,
                "port": ServerConfig.port,
                "version": "1.8.9",
                "username": AccountConfig.email,
                "auth": "microsoft",
                "profilesFolder": "/root/.minecraft/nmp-cache",
                "viewDistance": "tiny",
            }
        )
        print(f"{Color.GREEN}Minecraft{Color.RESET} > Initialized")
        botcls = cls(client, bot)
        client.mineflayer_bot = botcls
        botcls._starting = True
        try:
            botcls.oncommands()
        except Exception:
            # (A "Call to 'on' timed out" used to stop this bot and then build a second one
            # on top of the restarted one: two logins on one account kick each other.)
            botcls._stopped = True
            client.mineflayer_bot = None
            raise
        print(f"{Color.GREEN}Minecraft{Color.RESET} > Events registered")
        botcls._starting = False
        return botcls

    @staticmethod
    async def watchdog(client):
        """Every WATCHDOG_EVERY seconds: is there a bot, is it getting somewhere, and (once it
        is logged in) does the link to Minecraft still answer? The restart handlers above
        cover a disconnect they hear about; this covers the ones they never do (a login that
        hangs, a restart that failed, an event that was lost, a Node helper that died)."""
        unavailable_since = None
        while not client.is_closed():
            await asyncio.sleep(WATCHDOG_EVERY)
            try:
                bot = client.mineflayer_bot
                now = time.time()
                if bot is not None and bot.is_online():
                    unavailable_since = None
                    if await bot.responds():
                        bot._probe_failures = 0
                    else:
                        bot._probe_failures += 1
                        print(f"{Color.GREEN}Minecraft{Color.RESET} > Watchdog: the link to Minecraft did not answer "
                              f"({bot._probe_failures}/{PROBE_FAILURES_LIMIT})")
                        if bot._probe_failures >= PROBE_FAILURES_LIMIT:
                            print(f"{Color.GREEN}Minecraft{Color.RESET} > Watchdog: it is not coming back, starting over")
                            _in_thread(bot.stop, True)
                    continue

                # No bot, or not logged in (yet)
                if unavailable_since is None:
                    unavailable_since = now
                elif now - unavailable_since > GIVE_UP_AFTER:
                    print(f"{Color.GREEN}Minecraft{Color.RESET} > Watchdog: no logged-in bot for {int((now - unavailable_since) // 60)} "
                          "minutes, leaving so that Docker starts the program again")
                    _hard_exit(1)
                    return
                if _restart_lock.locked():
                    continue                      # a restart is already waiting or logging in
                if bot is None:
                    print(f"{Color.GREEN}Minecraft{Color.RESET} > Watchdog: there is no bot, starting one")
                    _in_thread(ensure_bot, client)
                elif not bot.is_online() and now - bot.created_at > STARTUP_LIMIT:
                    print(f"{Color.GREEN}Minecraft{Color.RESET} > Watchdog: still not logged in after {STARTUP_LIMIT}s, starting over")
                    _in_thread(bot.stop, True)
            except Exception as e:
                print(f"{Color.GREEN}Minecraft{Color.RESET} > Watchdog error: {e}")
                traceback.print_exc()
