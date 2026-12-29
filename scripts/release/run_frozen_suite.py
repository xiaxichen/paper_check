"""Run the independent rule/parse fixtures with the actual signed application's interpreter.

The product is imported before the external scoring harness is put on the
module search path. Verify all product inputs and record the loaded modules.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[2]
SUITES={"rules":("QA-审稿","review_qa.py"),"parse":("QA-解析与长稿","parse_qa.py")}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("group",choices=SUITES)
    cli.add_argument("--report",type=Path,required=True)
    cli.add_argument("--build",required=True)
    cli.add_argument("--repeats",type=int,choices=(1,2,3),default=3)
    args=cli.parse_args()
    folder,script=SUITES[args.group]
    here=ROOT/"tests"/"frozen"/folder
    output=ROOT/"验收记录"/"独立复验"/folder
    report=(output/args.report if args.report.parent==Path('.') else args.report).resolve()
    if not __debug__ or not sys.flags.isolated or not sys.dont_write_bytecode:
        raise SystemExit("Use the application interpreter with -IB.")
    if report.parent!=output or report.suffix!=".json" or report.exists():
        raise SystemExit("Choose a new JSON report inside "+str(output))
    runtime=Path(sys.executable).resolve().parents[1]
    assert runtime.parts[-3:]==("Contents","Resources","python")
    contents=runtime.parents[1]
    helper=contents/"MacOS/PapercheckOCR"
    manifest=contents/"Resources/build.json"
    expected=json.loads(manifest.read_text())
    packages=runtime/"lib/python3.12/site-packages"

    def verify():
        for name,checksum in expected["sourceSHA256"].items():
            assert digest(ROOT/name)==checksum, name
            if name.startswith(("papercheck/server/","papercheck/frontend/")):
                assert digest(packages/Path(name).relative_to("papercheck"))==checksum
        return digest(manifest)

    before=verify()
    for name in list(os.environ):
        if name.startswith("PAPERCHECK_"):
            del os.environ[name]
    import server
    assert Path(server.__file__).resolve().is_relative_to(packages)
    sys.path.insert(0,str(here))
    if args.group=="parse":
        import safety  # installs the same offline guard and clears inherited settings
        # Only the independent observer uses psutil to sample peak memory.
        # Import that one package by name without adding a development site
        # directory where optional document layout providers could be picked up.
        from importlib.machinery import PathFinder
        from importlib.util import module_from_spec
        qa_path = ROOT/"papercheck/.venv/lib/python3.12/site-packages"
        spec = PathFinder.find_spec("psutil",[str(qa_path)])
        assert spec and spec.loader
        sys.modules["psutil"] = observer = module_from_spec(spec)
        spec.loader.exec_module(observer)
        metadata = tempfile.TemporaryDirectory(prefix="qa-resource-metadata-")
        records = list(qa_path.glob("psutil-*.dist-info"))
        assert len(records)==1
        (Path(metadata.name)/records[0].name).symlink_to(records[0],target_is_directory=True)
        sys.path.append(metadata.name)
    os.environ["PAPERCHECK_OCR_HELPER"]=str(helper)
    sys.argv=[str(here/script),"--report",str(report),"--build",args.build,"--repeats",str(args.repeats)]
    rc=0
    try:
        runpy.run_path(str(here/script),run_name="__main__")
    except SystemExit as e:
        rc=e.code or 0
    assert before==verify()
    modules=[Path(module.__file__).resolve() for name,module in sys.modules.items()
             if (name=="server" or name.startswith("server.")) and getattr(module,"__file__",None)]
    assert len(modules)>=20 and all(m.is_relative_to(packages/"server") for m in modules)
    summary={
        "build":args.build,"package":expected["name"],"group":args.group,
        "completed":datetime.now(timezone.utc).isoformat(),
        "verifiedSourceFiles":len(expected["sourceSHA256"]),"manifestSHA256":before,
        "qaOnlyDependencies":["psutil"] if args.group=="parse" else [],
        "interpreterSHA256":digest(Path(sys.executable)),"ocrHelperSHA256":digest(helper),
        "productModules":{str(m.relative_to(packages)):digest(m) for m in sorted(set(modules))},
        "reportSHA256":digest(report) if report.exists() else None,
        "exitCode":rc,
    }
    report.with_suffix(".runtime.json").write_text(json.dumps(summary,indent=2,ensure_ascii=False))
    if args.group=="parse":
        metadata.cleanup()
    return rc


if __name__=="__main__":
    raise SystemExit(main())
