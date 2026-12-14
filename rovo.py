"""Jira через подключение хаба к Atlassian (Rovo MCP): сервер берётся из каталога хаба (hub.json → mcp: тот, что
ходит на mcp.atlassian.com), вход — тот же, что у сессий (mcp-remote хранит его в ~/.mcp-auth), свой токен не нужен.
Только чтение: поиск задач по JQL и чтение задачи."""
import glob
import hashlib
import json
import os
import signal
import subprocess
import threading
import queue
import shutil
import time

# свой process group (POSIX) или своя группа процессов (Windows)
GROUP = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
MCP = ["npx", "-y", "mcp-remote", "https://mcp.atlassian.com/v1/mcp"]   # нет в каталоге — как в README Atlassian


def server(cfg):
    """Команда и окружение сервера Atlassian из каталога хаба: stdio-сервер, в args которого mcp.atlassian.com."""
    for m in (cfg.get("mcp") or {}).values():
        srv = m.get("server") or {}
        if srv.get("command") and any("mcp.atlassian.com" in str(a) for a in srv.get("args") or []):
            return [srv["command"], *(srv.get("args") or [])], srv.get("env") or {}
    return MCP, {}


def logged_in(cmd, env):
    """Есть ли у mcp-remote сохранённый вход для этого сервера: <MCP_REMOTE_CONFIG_DIR | ~/.mcp-auth>/mcp-remote-*/
    <md5(адрес)>_tokens.json. Без входа mcp-remote сам открывает владельцу браузер — при каждом старте плагина и раз в
    JIRA_EVERY; доска фоновая, звать владельца ей нельзя. Не mcp-remote — не наше дело, считаем, что вход есть."""
    if not any("mcp-remote" in str(a) for a in cmd):
        return True
    url = next((str(a) for a in cmd if str(a).startswith("https://")), None)
    if not url:
        return True
    base = env.get("MCP_REMOTE_CONFIG_DIR") or os.environ.get("MCP_REMOTE_CONFIG_DIR") or \
        os.path.join(os.path.expanduser("~"), ".mcp-auth")
    key = hashlib.md5(url.encode()).hexdigest()
    return bool(glob.glob(os.path.join(base, "mcp-remote-*", key + "_tokens.json")))


class Rovo:
    def __init__(self, cfg, timeout=60):
        cmd, env = server(cfg)
        if not logged_in(cmd, env):
            raise RuntimeError("нет входа mcp-remote в Atlassian — войти: npx -y mcp-remote https://mcp.atlassian.com/v1/mcp")
        cmd = [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]   # Windows: npx — это npx.cmd, без пути Popen его не находит
        # свой process group: npx поднимает mcp-remote отдельным процессом (node) — закрыть надо всю группу, иначе он
        # переживает закрытие npx и остаётся сиротой
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, env={**os.environ, **env}, **GROUP)
        self.q, self.n, self.timeout = queue.Queue(), 0, timeout
        threading.Thread(target=self._read, daemon=True).start()
        self.call_raw("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "hub-jira-board", "version": "0.1"}})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self):
        for line in self.p.stdout:
            try:
                self.q.put(json.loads(line))
            except ValueError:
                pass

    def _send(self, msg):
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()

    def call_raw(self, method, params):
        self.n += 1
        self._send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        # срок на весь вызов, не на строку: mcp-remote, ждущий входа, пишет своё — и q.get с таймаутом на строку висел часами
        end = time.monotonic() + self.timeout
        while True:
            msg = self.q.get(timeout=max(0.1, end - time.monotonic()))
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "ошибка MCP")[:200])
                return msg["result"]

    def tool(self, name, args):
        res = self.call_raw("tools/call", {"name": name, "arguments": args})
        text = "".join(c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text")
        if res.get("isError"):
            raise RuntimeError(text[:200])
        return json.loads(text)

    def close(self):
        try:
            if os.name == "nt":   # npx.cmd → node → mcp-remote: закрыть всё дерево
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.p.pid)], capture_output=True)
            else:
                os.killpg(self.p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            self.p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
