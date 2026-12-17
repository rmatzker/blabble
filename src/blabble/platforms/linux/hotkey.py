"""KDE GlobalShortcuts portal client.

Registers shortcuts via the freedesktop portal so they're managed by KWin
and reconfigurable in System Settings → Shortcuts.
"""
import asyncio
import logging
import secrets
from typing import Any

from dbus_next import Message, MessageType, Variant
from dbus_next import introspection as intr
from dbus_next.aio import MessageBus

from ..base import AsyncCallback, ShortcutSpec

log = logging.getLogger(__name__)

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
GS_IFACE = "org.freedesktop.portal.GlobalShortcuts"
REQUEST_IFACE = "org.freedesktop.portal.Request"
REGISTRY_IFACE = "org.freedesktop.host.portal.Registry"
APP_ID = "blabble"

# dbus-next's introspection parser rejects hyphenated property names
# that the portal exposes (e.g. `power-saver-enabled`). Hand-rolled XML
# scoped to just the interfaces we actually call avoids the parse error.
_PORTAL_INTROSPECTION_XML = """
<node>
  <interface name="org.freedesktop.portal.GlobalShortcuts">
    <method name="CreateSession">
      <arg type="a{sv}" name="options" direction="in"/>
      <arg type="o" name="handle" direction="out"/>
    </method>
    <method name="BindShortcuts">
      <arg type="o" name="session_handle" direction="in"/>
      <arg type="a(sa{sv})" name="shortcuts" direction="in"/>
      <arg type="s" name="parent_window" direction="in"/>
      <arg type="a{sv}" name="options" direction="in"/>
      <arg type="o" name="handle" direction="out"/>
    </method>
    <method name="ListShortcuts">
      <arg type="o" name="session_handle" direction="in"/>
      <arg type="a{sv}" name="options" direction="in"/>
      <arg type="o" name="handle" direction="out"/>
    </method>
    <signal name="Activated">
      <arg type="o" name="session_handle"/>
      <arg type="s" name="shortcut_id"/>
      <arg type="t" name="timestamp"/>
      <arg type="a{sv}" name="options"/>
    </signal>
    <signal name="Deactivated">
      <arg type="o" name="session_handle"/>
      <arg type="s" name="shortcut_id"/>
      <arg type="t" name="timestamp"/>
      <arg type="a{sv}" name="options"/>
    </signal>
    <signal name="ShortcutsChanged">
      <arg type="o" name="session_handle"/>
      <arg type="a(sa{sv})" name="shortcuts"/>
    </signal>
  </interface>
</node>
"""


class PortalHotkey:
    def __init__(self, bus: MessageBus):
        self.bus = bus
        self.session_handle: str | None = None
        self._pending_requests: dict[str, asyncio.Future] = {}
        self._activated_callbacks: dict[str, AsyncCallback] = {}
        self._gs_iface = None

    async def setup(self, shortcuts: list[ShortcutSpec]) -> None:
        await self._add_match(
            f"type='signal',interface='{REQUEST_IFACE}',member='Response'"
        )
        self.bus.add_message_handler(self._on_message)

        introspection = intr.Node.parse(_PORTAL_INTROSPECTION_XML)
        proxy = self.bus.get_proxy_object(PORTAL_BUS, PORTAL_PATH, introspection)
        self._gs_iface = proxy.get_interface(GS_IFACE)
        self._gs_iface.on_activated(self._on_activated)

        await self._register_app_id()
        self.session_handle = await self._create_session()
        log.info("portal session: %s", self.session_handle)

        # Always bind, even when ListShortcuts says the shortcuts survived
        # from a prior session. Since Plasma 6.7.4 the key grab is only
        # (re)activated by BindShortcuts — a session that merely lists its
        # shortcuts never receives Activated signals. Rebinding is safe:
        # existing shortcuts keep their stored trigger (preferred_trigger
        # only seeds brand-new ones), so user customizations survive.
        existing = await self._list_shortcuts()
        existing_ids = {sid for sid, _ in existing}
        new = [s.id for s in shortcuts if s.id not in existing_ids]

        await self._bind_shortcuts(shortcuts)
        log.info("shortcuts bound: %s%s",
                 [s.id for s in shortcuts],
                 f" (new: {new})" if new else "")

    async def rebind(self, shortcuts: list[ShortcutSpec]) -> None:
        # KWin owns the binding once registered; the config value is only
        # the initial suggestion. Users rebind in System Settings.
        log.info("hotkey config changed; on KDE rebind in System Settings → Shortcuts")

    def on_shortcut(self, shortcut_id: str, callback: AsyncCallback) -> None:
        self._activated_callbacks[shortcut_id] = callback

    async def _add_match(self, rule: str) -> None:
        await self.bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=[rule],
            )
        )

    def _on_message(self, message: Message) -> None:
        if message.message_type != MessageType.SIGNAL:
            return
        if message.interface != REQUEST_IFACE or message.member != "Response":
            return
        future = self._pending_requests.pop(message.path, None)
        if future is None or future.done():
            return
        response_code, results = message.body
        if response_code == 0:
            future.set_result(results)
        else:
            future.set_exception(
                RuntimeError(f"portal Response code={response_code} on {message.path}")
            )

    def _on_activated(
        self,
        session_handle: str,
        shortcut_id: str,
        timestamp: int,
        options: dict[str, Any],
    ) -> None:
        if session_handle != self.session_handle:
            return
        cb = self._activated_callbacks.get(shortcut_id)
        if cb is None:
            log.debug("activated %s but no handler", shortcut_id)
            return
        asyncio.create_task(cb())

    def _expect_response(self) -> tuple[dict[str, Variant], str, asyncio.Future]:
        """Start listening for a Request's Response *before* making the call.

        The portal sends the method reply (carrying the request path) and the
        Response signal back to back. dbus-next dispatches every buffered
        message in one go, so a fast Response (ListShortcuts needs no UI) is
        handled before the awaiting coroutine resumes. Registering the future
        only after the call returned meant that signal was dropped and we
        sat out the full timeout. The spec makes the path predictable:
        /org/freedesktop/portal/desktop/request/SENDER/TOKEN.
        """
        token = secrets.token_hex(8)
        sender = self.bus.unique_name.lstrip(":").replace(".", "_")
        path = f"{PORTAL_PATH}/request/{sender}/{token}"
        future = asyncio.get_event_loop().create_future()
        self._pending_requests[path] = future
        return {"handle_token": Variant("s", token)}, path, future

    async def _request(self, start, *, timeout: float = 30.0) -> dict:
        """Run one portal Request: start(opts) issues the call."""
        opts, path, future = self._expect_response()
        try:
            returned = await start(opts)
            if returned != path:
                # Pre-1.0 portals ignore handle_token; follow what they gave us.
                self._pending_requests.pop(path, None)
                if not future.done():
                    future = asyncio.get_event_loop().create_future()
                    self._pending_requests[returned] = future
                path = returned
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending_requests.pop(path, None)

    async def _retrying(self, what: str, start, *, timeout: float, attempts: int = 3) -> dict:
        """_request with retries on timeout. Only for idempotent calls."""
        for attempt in range(1, attempts + 1):
            try:
                return await self._request(start, timeout=timeout)
            except asyncio.TimeoutError:
                if attempt == attempts:
                    raise
                log.warning("portal %s timed out (attempt %d/%d); retrying",
                            what, attempt, attempts)

    async def _register_app_id(self) -> None:
        # xdg-desktop-portal >= 1.22 makes GlobalShortcuts.CreateSession fail
        # with "An app id is required" for unsandboxed apps (no Flatpak/Snap
        # id to infer). Declaring one via the host Registry portal satisfies
        # the requirement. Missing on older portals — treat that as harmless.
        try:
            await self.bus.call(
                Message(
                    destination=PORTAL_BUS,
                    path=PORTAL_PATH,
                    interface=REGISTRY_IFACE,
                    member="Register",
                    signature="sa{sv}",
                    body=[APP_ID, {}],
                )
            )
        except Exception as e:
            log.warning("could not register app id via host portal: %s", e)

    async def _create_session(self) -> str:
        # session_handle_token MUST be stable across restarts on KDE — Plasma's
        # portal stores per-app bindings under [token_<session_handle_token>]
        # in kglobalshortcutsrc. A fresh random token every run = a fresh
        # consent prompt every run, plus an orphan group left behind.
        # Not retried: a second CreateSession with the same token while the
        # first may still be live would collide.
        async def start(opts):
            opts["session_handle_token"] = Variant("s", "blabble")
            return await self._gs_iface.call_create_session(opts)

        result = await self._request(start)
        return result["session_handle"].value

    async def _list_shortcuts(self) -> list[tuple[str, dict]]:
        result = await self._retrying(
            "ListShortcuts",
            lambda opts: self._gs_iface.call_list_shortcuts(self.session_handle, opts),
            timeout=10.0,
        )
        shortcuts_var = result.get("shortcuts")
        if shortcuts_var is None:
            return []
        return [(sid, props) for sid, props in shortcuts_var.value]

    async def _bind_shortcuts(self, shortcuts: list[ShortcutSpec]) -> None:
        binding = []
        for s in shortcuts:
            opts: dict[str, Variant] = {
                "description": Variant("s", s.description or s.id),
            }
            if s.preferred_trigger:
                opts["preferred_trigger"] = Variant("s", s.preferred_trigger)
            binding.append([s.id, opts])

        # First run shows a KDE consent dialog, so give the user time.
        await self._retrying(
            "BindShortcuts",
            lambda opts: self._gs_iface.call_bind_shortcuts(
                self.session_handle, binding, "", opts),
            timeout=60.0,
        )
