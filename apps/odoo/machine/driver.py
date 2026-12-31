"""The hands inside the machine: a browser signed in to Odoo, and a reader of what Postgres committed.

It takes one JSON request per line on 127.0.0.1:7000 and answers one line for each. The engine reaches it through
virtax's own channel into the machine, so no port is open to any network.

It is part of what is captured: a machine started from a point has this process in it, mid-request and all. That is
why each connection has a reader of its own. A fork wakes up holding a connection to an engine that is not there.
"""

import base64
import ctypes
import glob
import json
import os
import queue
import re
import socket
import subprocess
import threading
import time
import traceback
import urllib.request

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

ODOO = "http://127.0.0.1:8069"
SIZE = {"width": 1360, "height": 850}
LIBC = ctypes.CDLL(None, use_errno=True)
PIDFD_GETFD = 438  # the same number on x86-64 and arm64


def run(*command):
    return subprocess.run(command, capture_output=True, text=True)


def sql(query):
    done = run(
        "psql", "-U", "odoo", "-h", "/var/run/postgresql", "-d", "shop", "-AtX", "-v", "ON_ERROR_STOP=1", "-c", query
    )
    if done.returncode:
        raise RuntimeError(done.stderr.strip()[:300])
    return done.stdout.rstrip("\n")


class Browser:
    def __init__(self, playwright):
        self.browser = playwright.chromium.launch(args=["--no-sandbox", "--disable-gpu"])
        self.page = self.browser.new_context(viewport=SIZE).new_page()
        self.page.set_default_timeout(90000)  # the very first page is slow: nothing of Odoo is in memory yet
        self.waiting = {}  # requests under way, and since when
        self.last = time.monotonic()
        self.page.on("request", self._asked)
        self.page.on("requestfinished", self._answered)
        self.page.on("requestfailed", self._answered)
        self.page.on("framenavigated", lambda f: self.waiting.clear() if f == self.page.main_frame else None)
        self.page.on("dialog", lambda d: d.accept())
        self.page.goto(ODOO + "/web/login")
        self.page.fill("#login", "admin")
        self.page.fill("#password", "admin")
        self.page.click("button[type=submit]")
        self.page.wait_for_selector(".o_main_navbar")
        self.settle()
        self.page.set_default_timeout(8000)

    def _asked(self, request):
        kinds = ("xhr", "fetch", "document", "script")
        if request.resource_type in kinds and not re.search("websocket|/bus/|worker", request.url):
            self.waiting[request] = self.last = time.monotonic()

    def _answered(self, request):
        if self.waiting.pop(request, None):
            self.last = time.monotonic()

    def settle(self, quiet=0.25, limit=45):
        """Waits until Odoo has answered everything and shows no spinner. False if that took too long.

        The page is asked when it has nothing to compute, because a machine that has just woken up is slow: a click may
        still be on its way through Odoo's own code, and the request that comes of it not sent yet."""
        busy = """() => new Promise(tell => requestIdleCallback(() => tell(
            !!document.querySelector('.o_loading_indicator, .o_blockUI') || !document.querySelector('.o_action_manager > *')
        ), {timeout: 3000}))"""
        end = time.monotonic() + limit
        self.last = time.monotonic()
        while time.monotonic() < end:
            self.page.wait_for_timeout(40)
            now = time.monotonic()
            self.waiting = {r: t for r, t in self.waiting.items() if now - t < 40}
            if self.waiting or now - self.last <= quiet:
                continue
            last = self.last
            try:
                still = self.page.evaluate(busy)
            except BrowserError:  # the page went on to another one while it was asked
                self.last = time.monotonic()
                continue
            if not still and not self.waiting and self.last == last:
                return True
        return False

    def look(self, shot):
        seen = {
            "url": self.page.url.replace(ODOO, ""),
            "title": self.page.title(),
            "page": self.page.aria_snapshot(mode="ai"),
        }
        if shot:
            seen["shot"] = base64.b64encode(self.page.screenshot(type="jpeg", quality=62)).decode()
        return seen

    def call(self, model, method, args):
        """Calls a method of Odoo as the user who is signed in, without touching the page."""
        params = {"model": model, "method": method, "args": args, "kwargs": {}}
        answer = self.page.request.post(ODOO + "/web/dataset/call_kw", data={"jsonrpc": "2.0", "params": params}).json()
        if "error" in answer:
            raise RuntimeError(answer["error"]["data"]["message"])
        return answer.get("result")

    def act(self, a):
        """Does one action. Answers where on the page it was done, for whoever watches."""
        page, kind, box = self.page, a["action"], None
        if kind in ("click", "fill", "type"):
            target = page.locator("aria-ref=" + str(a["ref"]))
            try:
                target.scroll_into_view_if_needed(timeout=2000)
                box = target.bounding_box(timeout=2000)
            except BrowserError:
                pass
        text = str(a.get("text", ""))
        if kind == "click":
            target.click()
        elif kind == "fill":
            target.fill(text)
        elif kind == "type":
            target.click()
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.type(text, delay=15)
            page.wait_for_timeout(350)
        elif kind == "press":
            page.keyboard.press(a["key"])
        elif kind == "goto":
            page.goto(ODOO + a["url"] if a["url"].startswith("/") else a["url"])
        elif kind == "back":
            page.go_back()
        elif kind == "wait":
            page.wait_for_timeout(1000)
        else:
            raise ValueError(f"there is no action {kind!r}")
        return box


def changes(since):
    """Every row that was committed after `since`, as Postgres's own log tells it."""
    rows = sql(
        "select json_build_array(lsn, data) from pg_logical_slot_peek_changes('takeback', null, null) "
        f"where lsn > '{since}'::pg_lsn and data like 'table %'"
    )
    return [json.loads(line) for line in rows.split("\n") if line]


def cut_connections():
    """Ends every TCP connection that leaves the machine, and says how many there were.

    After a fork the other end belongs to the machine this one was copied from, so whoever waits for an answer here
    would wait until a timeout. virtax's kernel can not destroy a socket from outside (it has no INET_DIAG), so this
    borrows each socket from the process that has it and shuts it down. The process reads the end of its connection at
    once, which is something every program is ready for."""
    leaving = set()
    for table, loopback in (("/proc/net/tcp", "0100007F"), ("/proc/net/tcp6", "00000000000000000000000001000000")):
        with open(table) as lines:
            for line in list(lines)[1:]:
                _, _, remote, state, *rest = line.split()
                to = remote.split(":")[0]
                if state != "0A" and to != loopback and not to.endswith("FFFF00000100007F") and set(to) != {"0"}:
                    leaving.add(f"socket:[{rest[5]}]")
    cut = 0
    for link in glob.glob("/proc/[0-9]*/fd/*") if leaving else []:
        try:
            if os.readlink(link) not in leaving:
                continue
            _, _, pid, _, number = link.split("/")
            process = os.pidfd_open(int(pid))
            try:
                borrowed = LIBC.syscall(PIDFD_GETFD, process, int(number), 0)
                if borrowed >= 0:
                    with socket.socket(fileno=borrowed) as s:
                        s.shutdown(socket.SHUT_RDWR)
                        cut += 1
            finally:
                os.close(process)
        except OSError:
            continue  # the process or the socket is gone, which is as good
    return cut


class Wakes:
    """Cuts the connections once each time the machine wakes up as a copy started from a point.

    virtax's kernel module counts those times in a file. Watching it is quicker than waiting for the engine to reach
    this machine, so an app in the middle of handing over a mail hears at once that nobody is at the other end. When
    the engine asks for the same thing later, the app may already be sending again, and that connection is a good one."""

    COUNT = "/sys/kernel/virtax/restored"

    def __init__(self):
        self.lock = threading.Lock()
        self.seen = self.count()
        threading.Thread(target=self.watch, daemon=True).start()

    def count(self):
        try:
            with open(self.COUNT) as f:
                return f.read()
        except OSError:
            return None  # a virtax without the file: the engine's request is all there is

    def watch(self):
        while self.seen is not None:
            time.sleep(0.02)
            if self.count() != self.seen:
                self.cut()

    def cut(self):
        with self.lock:
            count = self.count()
            if count is not None and count == self.seen:
                return 0
            self.seen = count
            return cut_connections()


def handle(browser, wakes, q):
    do = q["do"]
    if do == "hello":
        return {}
    if do == "look":
        return browser.look(q.get("shot"))
    if do == "act":
        error = box = None
        try:
            box = browser.act(q["a"])
        except Exception as e:
            error = str(e).split("\n")[0][:300]
        if not browser.settle():
            error = error or "Odoo has not answered yet and is still at work on it"
        return {**browser.look(q.get("shot")), "error": error, "box": box}
    if do == "mark":
        return {"lsn": sql("select pg_current_wal_lsn()")}
    if do == "changes":
        return {"changes": changes(q["since"])}
    if do == "sql":
        return {"out": sql(q["q"])}
    if do == "call":
        return {"out": browser.call(q["model"], q["method"], q["args"])}
    if do == "cut-connections":
        return {"cut": wakes.cut()}
    raise ValueError(do)


def serve(requests):
    def reader(connection):
        lines = connection.makefile("rw")
        try:
            for line in lines:
                requests.put((lines, line))
        except OSError:
            pass

    server = socket.create_server(("127.0.0.1", 7000))
    while True:
        connection, _ = server.accept()
        threading.Thread(target=reader, args=(connection,), daemon=True).start()


def main():
    while True:
        try:
            urllib.request.urlopen(ODOO + "/web/health", timeout=5).read()
            break
        except OSError:
            time.sleep(0.05)
    requests = queue.Queue()
    wakes = Wakes()
    with sync_playwright() as playwright:
        browser = Browser(playwright)
        threading.Thread(target=serve, args=(requests,), daemon=True).start()
        while True:
            lines, line = requests.get()  # the browser belongs to one thread, so one request at a time
            began = time.monotonic()
            try:
                answer = handle(browser, wakes, json.loads(line))
            except Exception as e:
                traceback.print_exc()
                answer = {"fail": repr(e)[:400]}
            answer["ms"] = round((time.monotonic() - began) * 1000)
            try:
                lines.write(json.dumps(answer) + "\n")
                lines.flush()
            except OSError:
                pass


main()
