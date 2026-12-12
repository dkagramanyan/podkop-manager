import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from podkop_manager.agent import AgentError
from podkop_manager.db import DB
from podkop_manager.hub import Hub
from podkop_manager import web
from podkop_manager.web import create_app, hash_password, check_password


class FakeAgent:
    async def call(self, *args, **kw):
        raise AgentError("unreachable", "no router in tests")


class FakeRouter:
    id = 1
    draft = None
    config = None
    undone = None
    agent = FakeAgent()
    status = {"fingerprint": "fp1", "podkop": {"version": "0.7.24"}}
    row = {"name": "home"}
    local_probe = None
    probe_cache = None
    online = True
    recent_bad: dict = {}

    def snapshot(self):
        return {"id": self.id, "draft": self.draft}


class FakeHub:
    src = Path(__file__).resolve().parents[1]
    key = Path("/nonexistent/id_ed25519")
    forward_key = Path("/nonexistent/id_forward")
    engine = {"state": "", "error": ""}
    _probe_rows: dict = {}
    auto_picks = Hub.auto_picks
    usage = Hub.usage
    load_config = Hub.load_config
    keep_rules = Hub.keep_rules
    restore_rules = Hub.restore_rules
    probe_config = Hub.probe_config
    probe_status = Hub.probe_status
    _avoided_links = Hub._avoided_links
    sub_links = Hub.sub_links
    agent_tried = Hub.agent_tried
    hold_list = Hub.hold_list
    keep_holds = Hub.keep_holds
    pinned = staticmethod(Hub.pinned)
    _avoid_tags = Hub._avoid_tags
    bad_servers = Hub.bad_servers
    forgive = Hub.forgive

    def local_probe_missing(self):
        return "sing-box not found"

    def cached_config(self, rt):
        return None

    def after_apply_now(self, rt):
        self.after_apply = rt

    async def refresh(self, rt):
        pass

    async def config(self, rid):
        return {"fingerprint": "fp1", "config": {"sections": [
            {"name": "settings", "type": "settings", "options": {"shutdown_correctly": "1"}},
            {"name": "main", "type": "section", "options": {"connection_type": "proxy", "proxy_config_type": "urltest"}}]}}

    def __init__(self, db=None):
        self.db = db
        self.routers = {1: FakeRouter()} if db else {}
        self.published = []
        self.jobs = set()

    def publish(self, msg):
        self.published.append(msg)

    def add_router(self, row):
        pass

    async def import_found(self, rid):
        pass

    def drop_pending(self, rid):
        for name in ("router_pending", "pending_version"):
            self.db.set_setting(f"{name}:{rid}", None)

    def _set_undone(self, rt, value):
        rt.undone = value

    def update_draft(self, rt):
        d = self.db.draft(rt.id)
        rt.draft = {"changes": 1, "base": d["base"], "updated": d["updated"]} if d else None

    async def start(self):
        pass

    async def check_usage(self, rt):
        pass

    async def stop(self):
        pass

    def subscribe(self):
        return asyncio.Queue()

    def unsubscribe(self, q):
        pass

    def get(self, rid):
        return self.routers[rid]


def client(tmp_path, with_router=False):
    db = DB(tmp_path / "m.db")
    if with_router:
        db.add_router("home", "192.168.1.1", 22, "ssh-ed25519 AAAA host")
    c = TestClient(create_app(db, FakeHub(db if with_router else None), "ssh-ed25519 AAAA test",
                              "secret-pass"))
    c.db = db
    return c


H = {"X-Podkop-Manager": "1"}


def test_password_hash():
    h = hash_password("x" * 10)
    assert check_password("x" * 10, h) and not check_password("y" * 10, h)


def test_login_required(tmp_path):
    with client(tmp_path) as c:
        assert c.get("/api/schema").status_code == 401
        assert c.get("/", follow_redirects=False).headers["location"] == "/login"
        r = c.post("/login", data={"user": "admin", "password": "wrong"}, follow_redirects=False)
        assert r.headers["location"] == "/login?bad=1"
        r = c.post("/login", data={"user": "root", "password": "secret-pass"}, follow_redirects=False)
        assert r.headers["location"] == "/login?bad=1"


def test_login_and_header_check(tmp_path):
    with client(tmp_path) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        assert c.get("/api/schema").json()["podkop"] == "0.7.24"
        assert c.get("/api/manager").json()["public_key"].startswith("ssh-ed25519")
        assert c.get("/api/routers").json() == []
        # a write without the manager's own header (e.g. from another site) is refused
        assert c.post("/api/routers", json={"host": "x"}).status_code == 403
        assert c.get("/api/routers/5/config").status_code == 404
        # the web interface's files are checked on every load, so an update shows without clearing the cache
        for path in ("/", "/login", "/static/app.js", "/static/app.css"):
            assert c.get(path).headers["cache-control"] == "no-cache", path
        etag = c.get("/static/app.js").headers["etag"]
        assert c.get("/static/app.js", headers={"If-None-Match": etag}).status_code == 304


def test_draft_api(tmp_path):
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        assert c.get("/api/routers/1/draft").json() is None
        cfg = {"sections": [{"name": "settings", "type": "settings", "options": {}}]}
        assert c.put("/api/routers/1/draft", json={"config": {"x": 1}}, headers=H).status_code == 400
        assert c.put("/api/routers/1/draft", json={"config": cfg, "base": "fp1"}, headers=H).json()["base"] == "fp1"
        d = c.get("/api/routers/1/draft").json()
        assert d["config"] == cfg and d["changes"] == 1
        assert c.delete("/api/routers/1/draft", headers=H).json() == {"ok": True}
        assert c.get("/api/routers/1/draft").json() is None


def test_logs_filters_and_parsed_fields(tmp_path):
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        c.db.add_log(1, "Sat Oct 17 23:18:40 2026 user.notice podkop: [info] Stopping", "podkop", "info")
        c.db.add_log(1, "Sat Oct 17 23:18:48 2026 daemon.err sing-box[1]: WARN[0000] slow", "sing-box", "warn")
        c.db.add_log(1, "Sat Oct 17 23:18:49 2026 daemon.err sing-box[1]: ERROR[0000] dead", "sing-box", "error")
        assert len(c.get("/api/routers/1/logs").json()) == 3
        rows = c.get("/api/routers/1/logs?source=sing-box&level=warn,error").json()
        assert [r["msg"] for r in rows] == ["slow", "dead"] and rows[0]["time"] == "23:18:48"
        assert [r["msg"] for r in c.get("/api/routers/1/logs?source=podkop,agent").json()] == ["Stopping"]


def test_stored_reverse_lookup_failures_become_noise(tmp_path):
    db = DB(tmp_path / "m.db")
    rid = db.add_router("home", "192.168.1.1", 22, "ssh-ed25519 AAAA host")
    ptr = ("Sat Oct 31 01:22:38 2026 daemon.err sing-box[1]: ERROR[0000] dns: server dns-server: "
           "exchange failed for lb._dns-sd._udp.113.65.7.12.in-addr.arpa. IN PTR: context deadline exceeded")
    db.add_log(rid, ptr, "sing-box", "error")                       # stored by 1.30.1 or older
    db.add_log(rid, "Sat Oct 31 01:22:40 2026 daemon.err sing-box[1]: ERROR[0000] dead", "sing-box", "error")
    db = DB(tmp_path / "m.db")
    assert [r["level"] for r in db.logs(rid)] == ["noise", "error"]
    assert [r["level"] for r in db.logs(rid, levels=["debug", "info", "warn", "error"])] == ["error"]   # Logs' "All"


def test_versions_trigger_reason_and_paging(tmp_path):
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        db = c.db
        v1 = db.add_version(1, {"sections": []}, [], "first", "fp0")
        db.update_version(v1, state="applied", details={"state": "applied", "fingerprint_after": "fp1",
                                                        "started": "2026-10-17T21:03:05Z",
                                                        "finished": "2026-10-17T21:03:21Z"})
        v2 = db.add_version(1, {"sections": []}, [], "second", "fp1", "restore")
        db.update_version(v2, state="reverted", details={"reason": "podkop did not start"})
        vs = c.get("/api/routers/1/versions").json()
        assert [v["id"] for v in vs] == [v2, v1]
        assert vs[0]["trigger"] == "restore" and vs[0]["reason"] == "podkop did not start"
        assert vs[1]["trigger"] == "web" and vs[1]["fingerprint_after"] == "fp1" and vs[1]["seconds"] == 16
        assert [v["id"] for v in c.get(f"/api/routers/1/versions?before={v2}").json()] == [v1]


def test_add_router_with_the_line_the_command_printed(tmp_path, monkeypatch):
    paired = []

    async def fake_pair(host, port, host_key, key):
        paired.append((host, port, host_key))
        if host == "10.0.0.9":
            raise AgentError("auth", "the router does not accept this manager's key: run the command on it first")
        return {"version": "0.4.0", "protocol": 1}

    monkeypatch.setattr(web, "pair", fake_pair)
    with client(tmp_path) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        cmd = c.post("/api/install-command", json={"allow_clash": "192.168.1.10", "close_clash": True}, headers=H).json()["command"]
        assert "/releases/download/v" in cmd and "--key 'ssh-ed25519 AAAA test'" in cmd
        assert "--allow-clash 192.168.1.10" in cmd and "--forward-key" not in cmd and "--keep-clash-open" not in cmd
        assert c.post("/api/install-command", json={"allow_clash": "1.2.3.4; reboot"}, headers=H).status_code == 400
        assert c.post("/api/routers", json={"pairing": "podkop-router 192.168.1.1"}, headers=H).status_code == 400
        line = "podkop-router 192.168.1.1 22 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHostKey"
        r = c.post("/api/routers", json={"pairing": line, "host": "10.0.0.9"}, headers=H)
        assert r.status_code == 400 and r.json()["error"]["code"] == "auth"
        assert c.db.routers() == []
        r = c.post("/api/routers", json={"pairing": line, "name": "home"}, headers=H)
        assert r.status_code == 200
        (row,) = c.db.routers()
        assert (row["name"], row["host"], row["port"], row["host_key"]) == (
            "home", "192.168.1.1", 22, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHostKey")
        assert c.post("/api/routers", json={"pairing": line}, headers=H).status_code == 400   # already added
    assert paired[-1] == ("192.168.1.1", 22, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHostKey")


def test_old_database_gets_new_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE logs (id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, t REAL NOT NULL,"
                      " line TEXT NOT NULL);"
                      "INSERT INTO logs (router_id, t, line) VALUES"
                      " (1, 1, 'Sat Oct 17 23:18:48 2026 daemon.err sing-box[1]: ERROR[0000] dead');"
                      "CREATE TABLE versions (id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, t REAL NOT NULL,"
                      " job TEXT, state TEXT NOT NULL, message TEXT, note TEXT, fingerprint_before TEXT,"
                      " config TEXT NOT NULL, diff TEXT NOT NULL, details TEXT);")
    con.close()
    db = DB(path)
    db.add_log(1, "x", "podkop", "warn")
    assert db.logs(1, levels=["warn"])[0]["source"] == "podkop"
    assert db.logs(1, sources=["sing-box"], levels=["error"])[0]["line"].endswith("dead")    # old line, filled in
    assert db.versions(1) == []


def test_auto_rules_api_and_preview_from_last_run(tmp_path):
    from test_podkop import ROWS
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        assert c.put("/api/routers/1/auto-rules/main", json={"youtube": "ru", "max_ping": 500}, headers=H).json()["youtube"] == "RU"
        assert c.put("/api/routers/1/auto-rules/bad-name", json={}, headers=H).status_code == 400
        assert c.put("/api/routers/1/auto-rules/netflix", json={"countries": ["Poland"]}, headers=H).status_code == 400
        r = c.put("/api/routers/1/auto-rules/netflix", json={"countries": ["pl"], "protocols": ["vless"], "top": 2,
                                                             "fallback": 1}, headers=H).json()
        assert r["countries"] == ["PL"] and r["top"] == 2
        assert [x["section"] for x in c.get("/api/routers/1/auto-rules").json()] == ["main", "netflix"]
        run = c.db.add_probe_run(1, "manual")
        c.db.finish_probe_run(run, "done", {"finished": "2026-10-17T21:00:00Z", "rows": ROWS})
        p = c.get("/api/routers/1/auto-rules/netflix/preview").json()
        assert [m["name"] for m in p["matched"]] == ["PL Fast", "PL Warsaw 5"]
        assert [m["name"] for m in p["fallback"]] == ["PL Krakow 1"] and p["has_links"]
        assert p["run"]["state"] is None         # the router does not answer: no run state
        assert c.delete("/api/routers/1/auto-rules/netflix", headers=H).json() == {"ok": True}
        assert c.get("/api/routers/1/auto-rules/netflix").status_code == 404


def test_keys_api(tmp_path):
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        c.put("/api/routers/1/probe", json={"keys": ["https://sub.example.com/a", "not a url"]}, headers=H)
        assert [(k["kind"], k["url"]) for k in c.db.keys(1)] == [("sub", "https://sub.example.com/a")]
        assert c.post("/api/routers/1/keys", json={"link": "vmess://x"}, headers=H).status_code == 400
        sub2 = c.post("/api/routers/1/keys", json={"link": "https://sub.example.com/b", "label": "b"}, headers=H).json()["id"]
        assert c.db.probe_settings(1)["keys"] == ["https://sub.example.com/a", "https://sub.example.com/b"]
        assert c.delete(f"/api/keys/{sub2}", headers=H).json() == {"ok": True}
        assert c.db.probe_settings(1)["keys"] == ["https://sub.example.com/a"]
        kid = c.post("/api/routers/1/keys", json={"link": "vless://x@h:1#fra", "limit_gb": 10}, headers=H).json()["id"]
        assert c.post("/api/routers/1/keys", json={"link": "vless://x@h:1#fra"}, headers=H).status_code == 400
        assert c.put(f"/api/keys/{kid}", json={"threshold": 20}, headers=H).status_code == 400
        assert c.put(f"/api/keys/{kid}", json={"reset_time": "25:00"}, headers=H).status_code == 400
        k = c.put(f"/api/keys/{kid}", json={"action": "avoid", "threshold": 80, "limit_source": "provider"}, headers=H).json()
        assert (k["action"], k["threshold"], k["limit_source"]) == ("avoid", 80, "manual")   # a link has no provider
        u = c.get("/api/routers/1/usage").json()
        assert [(x["label"], x["limit"]) for x in u["keys"]] == [("sub.example.com", 0), ("fra", 10 * 1024 ** 3)]
        assert c.delete(f"/api/keys/{kid}", headers=H).json() == {"ok": True}
        c.put("/api/routers/1/probe", json={"keys": []}, headers=H)
        assert c.db.keys(1) == []


def test_configs_save_export_import_load(tmp_path):
    from test_configs import UCI
    from test_podkop import ROWS
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        c.put("/api/routers/1/auto-rules/main", json={"countries": ["PL"], "top": 1, "fallback": 0}, headers=H)
        saved = c.post("/api/configs", json={"router_id": 1, "name": "now"}, headers=H).json()
        assert (saved["name"], saved["source"], saved["podkop"], saved["from_probe"]) == ("now", "home", "0.7.24", ["main"])
        r = c.get(f"/api/configs/{saved['id']}/file")
        assert "podkop-now.json" in r.headers["content-disposition"]
        assert "shutdown_correctly" not in r.text and r.json()["rules"]["main"]["countries"] == ["PL"]
        assert c.post("/api/configs", json={"router_id": 1, "from": "draft"}, headers=H).status_code == 400
        assert c.post("/api/configs", json={"router_id": "abc"}, headers=H).status_code == 400
        assert c.put("/api/routers/1/probe", json={"fix_fingerprint": True}, headers=H).json()["fix_fingerprint"] == 1
        assert c.post("/api/routers/1/diff", json={"config": "x"}, headers=H).status_code == 400
        # a file back in: our JSON, and podkop's own UCI
        again = c.post("/api/configs/import", json={"text": r.text, "file": "podkop-now.json"}, headers=H).json()
        assert (again["name"], again["source"], again["from_probe"]) == ("now", "file podkop-now.json", ["main"])
        uci = c.post("/api/configs/import", json={"text": UCI, "file": "podkop"}, headers=H).json()
        assert (uci["name"], uci["rules"], uci["from_probe"]) == ("podkop", ["main"], [])
        assert c.post("/api/configs/import", json={"text": "nonsense here"}, headers=H).status_code == 400
        # loading puts it into the draft; its rules get the last probe's servers
        c.db.delete_auto_rule(1, "main")
        run = c.db.add_probe_run(1, "manual")
        c.db.finish_probe_run(run, "done", {"finished": "2026-10-17T21:00:00Z", "rows": ROWS})
        assert c.post(f"/api/routers/1/configs/{again['id']}/load", headers=H).json() == {"ok": True}
        assert c.db.auto_rule(1, "main")["countries"] == ["PL"]
        main = c.db.draft(1)["config"]["sections"][1]["options"]
        assert main["urltest_proxy_links"] == [r["link"] for r in ROWS if r["node"] == "PL Fast"]
        c.post(f"/api/routers/1/configs/{uci['id']}/load", headers=H)     # a UCI file has no probe rules
        assert c.db.auto_rule(1, "main") is None
        assert c.put(f"/api/configs/{uci['id']}", json={"name": "lab"}, headers=H).json()["name"] == "lab"
        assert c.delete(f"/api/configs/{uci['id']}", headers=H).json() == {"ok": True}
        assert [x["name"] for x in c.get("/api/configs").json()] == ["now", "now"]


def test_draft_from_another_tab_is_not_overwritten(tmp_path):
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        cfg = {"sections": [{"name": "settings", "type": "settings", "options": {"a": "1"}}]}
        rev = c.put("/api/routers/1/draft", json={"config": cfg, "base": "fp1", "rev": None}, headers=H).json()["updated"]
        # tab B saves on top of the same draft
        assert c.put("/api/routers/1/draft", json={"config": cfg, "rev": rev}, headers=H).status_code == 200
        # tab A still holds the old revision: refused, both for a save and for dropping an empty draft
        assert c.put("/api/routers/1/draft", json={"config": cfg, "rev": rev}, headers=H).status_code == 409
        assert c.delete(f"/api/routers/1/draft?rev={rev}", headers=H).status_code == 409
        assert c.put("/api/routers/1/draft", json={"config": cfg, "rev": None}, headers=H).status_code == 409


def test_discard_puts_the_probe_rules_back(tmp_path):
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        c.db.set_auto_rule(1, "main", podkop_rule(countries=["DE"]))
        c.put("/api/routers/1/auto-rules/main", json={"countries": ["PL"]}, headers=H)
        c.put("/api/routers/1/auto-rules/netflix", json={}, headers=H)
        c.delete("/api/routers/1/draft", headers=H)                  # a page dropping an empty draft: rules stay
        assert sorted(r["section"] for r in c.db.auto_rules(1)) == ["main", "netflix"]
        c.delete("/api/routers/1/draft?discard=1", headers=H)        # Discard: as before the edits
        assert [(r["section"], r["countries"]) for r in c.db.auto_rules(1)] == [("main", ["DE"])]
        c.delete("/api/routers/1/auto-rules/main", headers=H)       # a new round of edits snapshots again
        c.delete("/api/routers/1/draft?discard=1", headers=H)
        assert [r["section"] for r in c.db.auto_rules(1)] == ["main"]


def podkop_rule(**kw):
    from podkop_manager import podkop
    return podkop.check_auto_rule(kw)


def test_rule_keys_api(tmp_path):
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        c.put("/api/routers/1/probe", json={"keys": ["https://sub.example.com/a"]}, headers=H)
        kid = c.db.keys(1)[0]["id"]
        c.db.update_key(kid, links=["vless://a@h:1#A", "vmess://x"])
        assert c.put("/api/routers/1/rule-keys/main", json={"keys": [kid]}, headers=H).json() == {"keys": [kid], "links": []}
        for bad in ([kid + 1], ["a"], [True], "x"):
            assert c.put("/api/routers/1/rule-keys/main", json={"keys": bad}, headers=H).status_code == 400
        r = c.get("/api/routers/1/rule-keys").json()
        assert r["rules"] == {"main": [kid]} and r["subs"][0]["links"] == ["vless://a@h:1#A"]   # only what podkop builds
        # own servers: kept when only keys are sent, each once, only podkop's protocols
        r = c.put("/api/routers/1/rule-keys/main", json={"keys": [kid], "links": [" trojan://m@h:2#M", "trojan://m@h:2#M"]}, headers=H).json()
        assert r == {"keys": [kid], "links": ["trojan://m@h:2#M"]}
        assert c.put("/api/routers/1/rule-keys/main", json={"keys": [kid]}, headers=H).json()["links"] == ["trojan://m@h:2#M"]
        for bad in (["vmess://x"], "trojan://m@h:2", [1]):
            assert c.put("/api/routers/1/rule-keys/main", json={"keys": [kid], "links": bad}, headers=H).status_code == 400
        assert c.get("/api/routers/1/rule-keys").json()["links"] == {"main": ["trojan://m@h:2#M"]}
        assert c.put("/api/routers/1/rule-keys/main", json={"keys": [], "links": []}, headers=H).json() == {"keys": [], "links": []}
        assert c.get("/api/routers/1/rule-keys").json()["rules"] == {}
        # a single link added as a key can be chosen too
        own = c.post("/api/routers/1/keys", json={"link": "vless://u@own.example:443#own", "label": "own"}, headers=H).json()["id"]
        assert c.put("/api/routers/1/rule-keys/main", json={"keys": [kid, own]}, headers=H).json()["keys"] == [kid, own]
        assert [(k["kind"], k["links"]) for k in c.get("/api/routers/1/rule-keys").json()["subs"]][-1] == ("link", ["vless://u@own.example:443#own"])


def test_agent_update_from_the_manager(tmp_path, monkeypatch):
    calls = []

    async def upgrade_agent(self, rid):
        calls.append(rid)
        return "j1"

    monkeypatch.setattr(FakeHub, "upgrade_agent", upgrade_agent, raising=False)
    with client(tmp_path, with_router=True) as c:
        assert c.post("/api/routers/1/agent-upgrade", headers=H).status_code == 401
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        assert c.post("/api/routers/1/agent-upgrade").status_code == 403       # no manager header
        assert c.post("/api/routers/1/agent-upgrade", headers=H).json() == {"job": "j1"}
        assert c.post("/api/routers/9/agent-upgrade", headers=H).status_code == 404
        assert calls == [1]


def test_health_needs_no_login(tmp_path):
    with client(tmp_path, with_router=True) as c:
        r = c.get("/health")
        assert r.status_code == 200 and r.json()["ok"] is True
        assert r.json()["routers"] == 1 and "online" in r.json()
        assert "home" not in r.text                      # no names without a login
        c.db.conn.close()
        assert c.get("/health").status_code == 503


def test_login_limit_per_address(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "LOGIN_FAILURES", 3)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    with client(tmp_path) as c:
        for _ in range(3):
            r = c.post("/login", data={"user": "admin", "password": "wrong"}, follow_redirects=False)
            assert r.headers["location"] == "/login?bad=1"
        # the right password is not even tried any more
        r = c.post("/login", data={"user": "admin", "password": "secret-pass"}, follow_redirects=False)
        assert r.headers["location"] == "/login?bad=locked"
        assert c.get("/api/schema").status_code == 401
        # the window passes
        monkeypatch.setattr(web.time, "time", lambda: 1e12)
        r = c.post("/login", data={"user": "admin", "password": "secret-pass"}, follow_redirects=False)
        assert r.headers["location"] == "/"
        assert c.get("/api/schema").status_code == 200


async def _no_sleep(_):
    pass


def test_saved_backups(tmp_path, monkeypatch):
    from podkop_manager import backup
    import asyncssh
    key = tmp_path / "data" / "id_ed25519"
    key.parent.mkdir()
    asyncssh.generate_private_key("ssh-ed25519").write_private_key(str(key))
    monkeypatch.setattr(FakeHub, "key", key)
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        assert c.get("/api/backups").json() == {"backups": [], "keep": backup.KEEP}
        names = []
        for i in range(3):
            monkeypatch.setattr(backup.time, "strftime", lambda fmt, *a, i=i: f"2026110{i}-1200" if "%Y%m%d" in fmt else "t")
            names.append(backup.save(c.db, key, keep=2).name)
        rows = c.get("/api/backups").json()["backups"]
        assert [r["name"] for r in rows] == names[:0:-1]           # the oldest is gone, newest first
        assert (key.parent / "backups" / names[0]).exists() is False
        r = c.get(f"/api/backups/{names[2]}")
        assert r.status_code == 200 and r.headers["content-type"] == "application/gzip"
        assert backup.restore(DB(tmp_path / "r.db"), tmp_path / "rkey", r.content).startswith("ssh-ed25519")
        assert c.get("/api/backups/..%2Fid_ed25519").status_code == 404
        assert c.get("/api/backups/podkop-manager-99999999-9999.tar.gz").status_code == 404


def test_logout_ends_the_session_everywhere_and_fonts_are_local(tmp_path):
    with client(tmp_path) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        assert c.get("/api/manager").status_code == 200
        cookie = c.cookies.get("podkop_manager")
        c.post("/logout")
        c.cookies.set("podkop_manager", cookie)               # a copy of the cookie made before the logout
        assert c.get("/api/manager").status_code == 401
        assert c.get("/", follow_redirects=False).headers["location"] == "/login"
        # nothing of the page comes from another site
        for page in ("/login", "/static/app.html"):
            assert "googleapis" not in c.get(page).text and "/static/fonts/fonts.css" in c.get(page).text
        r = c.get("/static/fonts/ibm-plex-sans-latin-400.woff2")
        assert r.status_code == 200 and "immutable" in r.headers["cache-control"]


def test_login_tries_sent_at_once_all_count(tmp_path):
    import concurrent.futures
    with client(tmp_path) as c:
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            got = list(pool.map(lambda _: c.post("/login", data={"user": "admin", "password": "x"}, follow_redirects=False)
                                .headers["location"], range(12)))
        assert got.count("/login?bad=locked") >= 2             # 10 tries per window, however they arrive
        r = c.post("/login", data={"user": "admin", "password": "secret-pass"}, follow_redirects=False)
        assert r.headers["location"] == "/login?bad=locked"


def test_support_report_has_the_stored_log_of_a_moment(tmp_path, monkeypatch):
    class ReportAgent:
        async def call(self, *args, payload=None, timeout=60):
            if args[0] == "logs":
                return ["now line"]
            raise AssertionError(args)

    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        rt = FakeRouter()
        rt.agent, rt.status, rt.row = ReportAgent(), {"agent": {"capabilities": ["route"]}}, {"name": "home"}
        rt.config, rt.proxies = None, None
        monkeypatch.setattr(FakeHub, "get", lambda self, rid: rt)
        c.db.add_log(1, "stored-line-42", "agent")
        t = c.db.logs(1)[0]["t"]
        r = c.get(f"/api/routers/1/support-report?at={t + 600}", headers=H)
        assert r.status_code == 200, r.text
        assert "stored-line-42" in r.text and "now line" in r.text and "zapret" not in r.text
        assert "stored-line-42" not in c.get(f"/api/routers/1/support-report?at={t + 7200}", headers=H).text


def test_where_does_it_go_names_the_rule_of_a_domain(tmp_path, monkeypatch):
    class RouteAgent:
        async def call(self, *args, payload=None, timeout=60):
            return {"target": "instagram.com", "kind": "domain", "match": {"rule": 3, "outbound": "meta-out", "list": "meta-user-domains-ruleset"}}

    rt = FakeRouter()
    rt.agent, rt.status = RouteAgent(), {"agent": {"capabilities": ["route"]}}
    rt.config, rt.names, rt.exits = {"config": {"sections": [{"type": "section", "name": "meta", "options": {"connection_type": "proxy"}}]}}, {}, {}
    rt.proxies = {"groups": [], "servers": []}
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        monkeypatch.setattr(FakeHub, "get", lambda self, rid: rt)
        rule = c.post("/api/routers/1/route", headers=H, json={"target": "instagram.com"}).json()["rule"]
        assert rule["section"] == "meta" and rule["by"] == "domains" and "zapret" not in rule


def test_late_notifications_are_sent_once_and_ones_queued_meanwhile_stay(tmp_path, monkeypatch):
    import time as _time
    from podkop_manager import notify
    db = DB(tmp_path / "m.db")
    hub = Hub(db, tmp_path / "id_ed25519", Path("."))
    db.set_setting("notify", {"telegram_token": "t", "telegram_chat": "c"})
    now = _time.time()
    db.set_setting("notify_queue", [{"t": now - 60, "message": "a"}, {"t": now - 3 * 86400, "message": "old"}])
    sent = []

    def send(settings, message, payload, only, silent):
        sent.append(message)
        if message.endswith(" a"):      # while it goes, another alert is queued
            db.set_setting("notify_queue", (db.get_setting("notify_queue") or []) + [{"t": now, "message": "b"}])
        return {}
    monkeypatch.setattr(notify, "send", send)

    async def go():
        await asyncio.gather(hub.flush_notifications(), hub.flush_notifications())
    asyncio.run(go())
    assert len([m for m in sent if m.endswith(" a")]) == 1 and not any("old" in m for m in sent)
    # b, queued while a went, was kept and sent by the second flush (which waited for the first)
    assert len([m for m in sent if m.endswith(" b")]) == 1 and db.get_setting("notify_queue") is None
