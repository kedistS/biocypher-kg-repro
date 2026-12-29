"""Internal worker. Load one configured ontology with the project's own adapter."""

import importlib
import json
import sys
from pathlib import Path


def main(kg, adapter):
    sys.path.insert(0, kg)
    module = importlib.import_module(adapter["module"])
    cls = getattr(module, adapter["cls"])
    obj = cls(write_properties=True, add_provenance=True, **adapter["args"])
    obj.update_graph()
    if obj.graph is None or len(obj.graph) == 0:
        raise ValueError("Empty graph")
    if obj.ontology == "go" and "--derive-go" in sys.argv[3:]:
        # The offline probe uses an existing go_meta.json. Force a namespace
        # extraction from this exact graph in the disposable working copy.
        proc = obj.go_subontology_processor
        proc.set_graph(obj.graph)
        if not proc.update_mapping(force=True) or not proc.mapping:
            raise ValueError("Unable to derive the GO mapping")
        meta = json.loads(Path(obj.cache_dir, "go_meta.json").read_text())
        expected = {"hash": meta["hash"], "version": meta.get("version")}
        if (
            json.loads(proc.version_file.read_text()).get("dependency_signature")
            != expected
        ):
            raise ValueError("GO mapping does not refer to the frozen ontology")


if __name__ == "__main__":
    main(sys.argv[1], json.loads(sys.argv[2]))
