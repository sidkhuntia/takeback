"""Runs inside a machine and speaks SMTP to the gateway by hand, to stop at the moments that matter.

    ghost        opens one connection, and leaves a second in the middle of a mail; goes on with both, and opens a
                 third, once /tmp/go is there
    half         stops with half of a mail sent
    unanswered   stops with a mail sent up to its last line, and sends that when /tmp/go is there
    unread       sends a whole mail, and does not read the answer until /tmp/go is there

The last three then do what an app does whose connection broke: they send the mail again until it is taken.
"""

import os
import socket
import sys
import time

GATEWAY = ("takeback-gateway", 25)


class Line:
    def __init__(self):
        self.s = socket.create_connection(GATEWAY, timeout=60)
        self.f = self.s.makefile("rb")
        self.hear()
        self.say("EHLO shop")

    def hear(self):
        while True:
            line = self.f.readline()
            if not line:
                raise ConnectionError("the line went dead")
            if line[3:4] == b" ":
                return line.decode().strip()

    def say(self, text):
        self.s.sendall(text.encode() + b"\r\n")
        return self.hear()

    def begin(self, name):
        self.say("MAIL FROM:<shop@example.com>")
        self.say("RCPT TO:<joel@example.com>")
        self.say("DATA")
        self.s.sendall(f"Message-ID: <{name}>\r\nTo: joel@example.com\r\nSubject: {name}\r\n\r\nhello\r\n".encode())

    def finish(self):
        return self.say(".")


def until_go():
    while not os.path.exists("/tmp/go"):
        time.sleep(0.02)


def tried(name, do):
    try:
        print(name, do(), flush=True)
    except OSError as e:
        print(name, "broken:", e, flush=True)


def fresh(name):
    line = Line()
    line.begin(name)
    return line.finish()


def ghost(name):
    idle, half = Line(), Line()
    half.begin(name + "-half")
    print("ready", flush=True)
    until_go()

    def go_on():
        idle.begin(name + "-idle")
        return idle.finish()

    tried("half", half.finish)
    tried("idle", go_on)
    tried("fresh", lambda: fresh(name + "-fresh"))
    print("over", flush=True)


def patient(how, name):
    line = Line()
    line.begin(name)
    began = time.monotonic()
    try:
        if how == "unread":
            line.s.sendall(b".\r\n")
        print("ready", flush=True)
        if how != "half":
            until_go()
        if how == "unanswered":
            line.s.sendall(b".\r\n")
            print("sent", flush=True)
        if how == "half":
            while True:  # an app that writes slowly
                line.s.sendall(b"and more\r\n")
                began = time.monotonic()
                time.sleep(0.05)
                if os.path.exists("/tmp/go"):
                    line.s.sendall(b".\r\n")
                    break
        began = time.monotonic()
        print("taken", line.hear(), flush=True)
        return
    except OSError as e:
        print("broken", round(time.monotonic() - began, 2), e, flush=True)
    while True:
        try:
            print("taken", fresh(name), flush=True)
            return
        except OSError:
            time.sleep(0.2)


how, name = sys.argv[1:]
ghost(name) if how == "ghost" else patient(how, name)
