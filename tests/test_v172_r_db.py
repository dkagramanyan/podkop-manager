"""1.72.0, Logs, review of the database: back to 1.71 for a while, then 1.72 again."""
from podkop_manager.db import DB

VPN_DOWN = ("Tue Dec 22 15:23:14 2026 daemon.err sing-box[1]: ERROR[0000] [7 14ms] connection: open connection to a.example.com:443 "
            "using outbound/direct[vpn_1-out]: lookup x: dial UDP connection: dial udp 192.0.2.60:53: route ip+net : no such network interface")


def test_vpn_errors_stored_by_1_71_after_a_downgrade_get_their_level_back(tmp_path):
    db = DB(tmp_path / "m.db")
    rid = db.add_router("home", "router", 22, "ssh-ed25519 AAAA")
    db.add_log(rid, VPN_DOWN, "sing-box", "error")
    db.conn.close()
    db = DB(tmp_path / "m.db")                                   # 1.72 has done its step
    db.x("CREATE INDEX logs_router ON logs (router_id, id)")     # 1.71 starts with this database ...
    db.add_log(rid, VPN_DOWN, "sing-box", "noise")               # ... and hides these errors, as it always did
    db.conn.close()
    db = DB(tmp_path / "m.db")
    assert [r["level"] for r in db.logs(rid)] == ["error", "error"]
    assert not db.q("SELECT 1 FROM sqlite_master WHERE name = 'logs_router'")
