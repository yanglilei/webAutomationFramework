"""Install reviewed packages without executing source or fetching dependencies."""
import base64
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from src.frame.common.exceptions import BusinessException
from src.frame.dao.db_manager import managed_db as db
from src.frame.services import snapshot_service, template_package as wire
from src.frame.services.remote_execution import fingerprint
from src.frame.services.template_transfer import _insert, _preflight, _requirements
from src.utils.sys_path_utils import SysPathUtils


ENDPOINT = "/templates/deliveries"


def verify(profile, row):
    spec = row["instruction"]
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(profile["delivery_key"], validate=True))
    key.verify(base64.b64decode(row["signature"], validate=True), wire.canonical(spec))
    if (spec["protocol"] != "crm-delivery-v1" or spec["device"] != profile["device_id"]
            or spec["installation"] != profile["installation_id"] or spec["action"] not in ("install", "remove")
            or not re.fullmatch("[0-9a-f]{32}", spec["nonce"])):
        raise InvalidSignature()
    return spec


def issuer(profile):
    return wire.sha(wire.canonical([profile["delivery_key"], profile["device_id"], profile["installation_id"]]))


def saved(nonce):
    with db.task_tmpl_dao.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM tb_crm_installations WHERE nonce=?", (nonce,)).fetchone()
        return dict(row) if row else None


def install(profile, row, data, version, local):
    spec = verify(profile, row)
    if spec["action"] != "install":
        raise InvalidSignature()
    nonce = spec["nonce"]
    old = saved(nonce)
    if old:
        if old["issuer"] != issuer(profile) or old["state"] == "removed" or not old["template_id"]:
            raise ValueError("安装记录已失效")
        return old
    body = wire.unpack(data)
    if wire.sha(wire.canonical(body)) != spec["digest"]:
        raise InvalidSignature()
    wire.review_sources(body)
    # Historical packages could contain a placeholder. Browser selection always belongs to this device.
    body["template"]["params"].pop("browser_exe_position", None)
    for node in body["nodes"].values():
        for layer in ("defaults", "binding"):
            node[layer].pop("browser_exe_position", None)
    root = Path(SysPathUtils.get_root_dir()).resolve()
    folder = root / "components" / "crm_installed" / ("v_" + nonce)
    if folder.resolve() != folder:
        raise ValueError("安装目录不能重定向")
    relative = {d: (folder / ("p_" + d) / "component.py").relative_to(root).as_posix()
                for d in body["plugins"]}
    paths = _preflight(body, root, version, relative)
    # All paths and filenames are generated locally. A staging failure leaves existing versions intact.
    created = []
    deps = {}
    try:
        for digest, path in paths.items():
            plugin = body["plugins"][digest]
            deps[digest] = plugin["requires"]
            path.parent.mkdir(parents=True, exist_ok=True)
            for target, content in ((path, base64.b64decode(plugin["source"], validate=True)),
                                    (path.with_name("requirements.txt"), "\n".join(plugin["requires"]).encode("ascii"))):
                with target.open("xb") as stream:
                    created.append(target)
                    stream.write(content)
        with db.task_tmpl_dao.get_db_connection(write=True) as conn:
            # Distinct database codes and paths allow old versions and local drafts to coexist.
            label = f"{spec['name']} · CRM V{spec['number']}"
            name, number = label, 1
            while conn.execute("SELECT 1 FROM tb_task_tmpl WHERE name=?", (name,)).fetchone():
                number += 1
                name = f"{label}（{number}）"
            body["template"]["name"] = name
            pk = _insert(conn, body, root, paths, local, prefix="crm_"+nonce+"_")
            hashes = {}
            snapshot = snapshot_service.capture(conn, pk)
            runtime = fingerprint(snapshot, root, component_hashes=hashes)
            for n in snapshot["task_nodes"]:
                code = n["code"][len("crm_"+nonce+"_"):]
                if hashes[n["node_id"]] != body["nodes"][code]["plugin"]:
                    raise ValueError("安装后文件不一致")
            conn.execute("INSERT INTO tb_crm_template_origin VALUES(?,?,?,1)", (pk, spec["key"], spec["revision"]))
            conn.execute("INSERT INTO tb_crm_installations VALUES(?,?,?,?,?,?,?,'pending')",
                         (nonce, issuer(profile), row["id"], pk, runtime, json.dumps(spec), json.dumps(deps)))
    except BaseException:
        for file in reversed(created):
            file.unlink(missing_ok=True)
        raise
    return saved(nonce)


def check_dependencies(record):
    from importlib.metadata import version
    folder = Path(SysPathUtils.get_root_dir()).resolve() / "components" / "crm_installed" / ("v_"+record["nonce"])
    for digest, pins in json.loads(record["dependencies"]).items():
        path = folder / ("p_"+digest) / "component.py"
        if path.resolve() != path or _requirements(path) != pins:
            raise ValueError("本机依赖清单有变化")
        for pin in pins:
            name, expected = pin.split("==")
            if version(name) != expected:
                raise ValueError("依赖版本有变化")


def current(record):
    check_dependencies(record)
    with db.task_tmpl_dao.get_db_connection() as conn:
        conn.execute("BEGIN")
        snapshot = snapshot_service.capture(conn, record["template_id"])
        if fingerprint(snapshot, SysPathUtils.get_root_dir()) != record["fingerprint"]:
            raise ValueError("本机模板已变化")
    return json.loads(record["spec"])["digest"]


def remove(profile, row, manager):
    spec = verify(profile, row)
    if spec["action"] != "remove":
        raise InvalidSignature()
    nonce = spec["nonce"]
    with manager._registry_lock, db.task_tmpl_dao.get_db_connection(write=True) as conn:
        record = conn.execute("SELECT * FROM tb_crm_installations WHERE nonce=? AND issuer=?",
                              (nonce, issuer(profile))).fetchone()
        if not record or record["state"] == "removed":
            return "removed"
        pk = record["template_id"]
        batches = list(conn.execute("SELECT batch_no,execute_status FROM tb_task_batch WHERE task_tmpl_id=?", (pk,)))
        if any(b[1] == 1 for b in batches):
            return "busy"
        try:
            manager.assert_available([b[0] for b in batches])
        except BusinessException:
            return "busy"
        if batches:
            # Batch snapshots own historical paths. Retain them without offering the template.
            conn.execute("UPDATE tb_task_tmpl SET status=2 WHERE id=?", (pk,))
        elif pk:
            conn.execute("DELETE FROM tb_user_preference WHERE key=?", (f"execution-policy:{pk}",))
            conn.execute("DELETE FROM tb_task_tmpl WHERE id=?", (pk,))
        conn.execute("UPDATE tb_crm_installations SET state='removed' WHERE nonce=?", (nonce,))
        if not batches:
            cleanup(conn, nonce, json.loads(record["dependencies"]))
    return "removed"


def cleanup(conn, nonce, dependencies):
    # Keep any shared paths, including references held by other workflows or batch snapshots.
    if conn.execute("SELECT 1 FROM tb_batch_config_snapshot WHERE instr(payload,?)>0 LIMIT 1", (nonce,)).fetchone():
        return
    root = Path(SysPathUtils.get_root_dir()).resolve()
    for digest, pins in dependencies.items():
        folder = root / "components" / "crm_installed" / ("v_"+nonce) / ("p_"+digest)
        if folder.resolve() != folder:
            continue
        path = folder / "component.py"
        relative = path.relative_to(root).as_posix()
        conn.execute("""DELETE FROM tb_node WHERE component_path=? AND substr(code,1,?)=?
            AND NOT EXISTS (SELECT 1 FROM tb_task_tmpl_node_mapping WHERE node_id=tb_node.id)""",
            (relative, len("crm_"+nonce+"_"), "crm_"+nonce+"_"))
        if conn.execute("SELECT 1 FROM tb_node WHERE instr(component_path,?)>0 LIMIT 1", (folder.name,)).fetchone():
            continue
        for file, expected in ((path, digest), (folder/"requirements.txt", wire.sha("\n".join(pins).encode("ascii")))):
            if file.is_file() and file.resolve() == file and wire.sha(file.read_bytes()) == expected:
                file.unlink()


def bindings(profile, inventory):
    with db.task_tmpl_dao.get_db_connection() as conn:
        rows = conn.execute("SELECT * FROM tb_crm_installations WHERE issuer=? AND state='installed'",
                            (issuer(profile),)).fetchall()
    result = []
    for record in rows:
        candidate = inventory.candidates.get(record["template_id"])
        if not candidate or candidate["digest"] != record["fingerprint"]:
            continue
        try:
            check_dependencies(record)
        except (ImportError, ValueError, OSError):
            continue
        spec = json.loads(record["spec"])
        result.append(dict(candidate, key=spec["key"], revision=spec["revision"], automatic=True,
                           delivery=record["nonce"], package_digest=spec["digest"]))
    return result


class Deliveries:
    """Runs on the inventory executor. UI choices cross the Qt boundary as plain data."""
    def __init__(self, manager, version, notify):
        self.manager, self.version, self.notify = manager, version, notify
        self.lock = Lock()
        self.waiting = {}
        self.history = {}
        self.seen = set()
        self.identity = None
        self.decisions = {}
        self.after = 0

    def snapshot(self):
        with self.lock:
            return {**self.history, **self.waiting}

    def mark_checked(self, nonce):
        with self.lock:
            item = self.history.get(nonce)
            if not item or item["state"] != "failed" or item["reason"] not in ("dependency", "storage"):
                return
            with db.task_tmpl_dao.get_db_connection(write=True) as conn:
                conn.execute("UPDATE tb_delivery_history SET checked=1 WHERE issuer=? AND nonce=?",
                             (self.identity, nonce))
            self.history[nonce] = dict(item, checked=True)

    def remember(self, spec, state, reason=None):
        nonce = spec["nonce"]
        item = dict(nonce=nonce, name=spec["name"], number=spec["number"], state=state, reason=reason, checked=False)
        with self.lock:
            self.waiting.pop(nonce, None)
            self.decisions.pop(nonce, None)
            self.history[nonce] = item
            with db.task_tmpl_dao.get_db_connection(write=True) as conn:
                conn.execute("""INSERT OR REPLACE INTO tb_delivery_history(issuer,nonce,name,number,state,reason)
                    VALUES(?,?,?,?,?,?)""", (self.identity, nonce, item["name"], item["number"], state, reason))

    def decide(self, nonce, accept, values):
        with self.lock:
            if nonce not in self.waiting or nonce in self.decisions:
                return
            self.waiting[nonce] = dict(self.waiting[nonce], state="sending")
            self.decisions[nonce] = (accept, values)

    def sync(self, protocol, profile):
        identity = issuer(profile)
        with db.task_tmpl_dao.get_db_connection() as conn:
            if identity != self.identity:
                records = conn.execute("SELECT * FROM tb_delivery_history WHERE issuer=? ORDER BY rowid DESC",
                                       (identity,)).fetchall()
                with self.lock:
                    self.identity = identity
                    self.history = {r["nonce"]:dict(r) for r in records}
                    self.waiting.clear()
                    self.decisions.clear()
                    self.seen.clear()
                    self.after = 0
            records = conn.execute("""SELECT * FROM tb_crm_installations WHERE issuer=? AND
                (state='pending' OR (state='installed' AND template_id IS NULL))""", (identity,)).fetchall()
        for record in records:
            self.receipt(protocol, record)
        result = protocol.post(ENDPOINT, {"after": self.after})
        items = result["rows"]
        self.after = items[-1]["id"] if items and result.get("more") else 0
        for row in items:
            try:
                self.process(protocol, profile, row)
            except (InvalidSignature, KeyError, TypeError, ValueError):
                # No action based on unsigned content. Report only to the bound CRM.
                if type(row.get("id")) is int and row.get("state") != "removing":
                    protocol.post(f"{ENDPOINT}/{row['id']}/report", dict(
                        nonce=row.get("instruction", {}).get("nonce"), state="failed", reason="signature"))
                continue
            except Exception as exc:
                if getattr(exc, "status", None) not in (404, 409):
                    raise

        if not self.after:
            with self.lock:
                for nonce in self.waiting.keys() - self.seen:
                    self.waiting.pop(nonce, None)
                    self.decisions.pop(nonce, None)
                self.seen.clear()

    def receipt(self, protocol, record):
        state = "installed" if record["template_id"] else "missing"
        try:
            protocol.post(f"{ENDPOINT}/{record['delivery_id']}/report",
                          dict(state=state, nonce=record["nonce"], local_id=record["template_id"],
                               fingerprint=record["fingerprint"]))
        except Exception as exc:
            if getattr(exc, "status", None) not in (404, 409):
                raise
            state = "inactive"
        with db.task_tmpl_dao.get_db_connection(write=True) as conn:
            conn.execute("UPDATE tb_crm_installations SET state=? WHERE nonce=? AND state!='removed'",
                         (state, record["nonce"]))
        self.remember(json.loads(record["spec"]), state)

    def process(self, protocol, profile, row):
        path = f"{ENDPOINT}/{row['id']}"
        spec = verify(profile, row)
        nonce = spec["nonce"]
        self.seen.add(nonce)
        def report(state, reason=None):
            protocol.post(path+"/report", dict(nonce=nonce, state=state, reason=reason))
            self.remember(spec, state, reason)
        if spec["action"] == "remove":
            report(remove(profile, row, self.manager))
            return
        old = saved(nonce)
        if old:
            if old["issuer"] == issuer(profile) and old["state"] != "removed":
                self.receipt(protocol, old)
            return
        if spec["client"] and self.version != spec["client"]:
            report("failed", "version")
            return
        confirm, values = True, {}
        slots = [s for s in spec["slots"] if s[1] != "browser_exe_position"]
        if not spec["auto"] or slots:
            with self.lock:
                result = self.decisions.get(nonce)
                if result is None:
                    if nonce not in self.waiting:
                        item = dict(spec, slots=slots, state="parameters" if slots else "confirm")
                        self.waiting[nonce] = item
                        self.notify(item)
                    return
                confirm, values = result
            if not confirm:
                report("rejected")
                return
        response = protocol.post(path+"/download", dict(nonce=nonce, confirmed=confirm))
        try:
            raw = base64.b64decode(response["package"], validate=True)
            record = install(profile, row, raw, self.version, values)
        except InvalidSignature:
            report("failed", "integrity")
        except ValueError as exc:
            text = str(exc)
            report("failed", "dependency" if "依赖" in text else "configuration" if "配置" in text else "integrity")
        except (BusinessException, KeyError, TypeError):
            report("failed", "configuration")
        except (OSError, sqlite3.Error):
            report("failed", "storage")
        else:
            self.receipt(protocol, record)
