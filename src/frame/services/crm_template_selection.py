"""Offline reader for historical binding files. Never publish these as device capabilities."""
from src.frame.services.crm_agent import ConnectionWorker
from src.frame.services.remote_execution import load_capabilities


def import_offers(path, names):
    bindings = ConnectionWorker.read_bindings(path)
    caps = load_capabilities(bindings)
    return [dict(binding, digest=cap["digest"],
                 display_name=names.get(int(binding["template_id"]), "待命名模板")[:150])
            for binding, cap in zip(bindings, caps)]
