"""Restore confirmed no-drill SMD pads in a single-board legacy EasyEDA export."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def read_source_pads(path):
    pads = defaultdict(dict)
    pcb_documents = set()
    with ZipFile(path) as archive:
        logs = [name for name in archive.namelist() if name.endswith(".epru")]
        if len(logs) != 1:
            raise ValueError("Expected exactly one .epru in the .epro2 source")
        with archive.open(logs[0]) as lines:
            document = None
            for raw in lines:
                if not raw.strip():
                    continue
                header, body = raw.decode("utf-8").strip().removesuffix("|").split("||", 1)
                header = json.loads(header)
                if header["type"] == "DOCHEAD":
                    info = json.loads(body)
                    document = info["uuid"]
                    if info.get("docType") == "PCB":
                        pcb_documents.add(document)
                elif header["type"] == "PAD" and document is not None:
                    if body:
                        pads[document][header["id"]] = json.loads(body)
                    else:
                        pads[document].pop(header["id"], None)
    return pads, pcb_documents


def restore_document(data, source_pads):
    rows = []
    fixed = 0
    unmatched = 0
    by_pin = defaultdict(list)
    for pad in source_pads:
        by_pin[(str(pad.get("num")), pad.get("layerId"))].append(pad)
    for line in data.decode("utf-8").splitlines(keepends=True):
        if line.lstrip().startswith('["PAD",'):
            row = json.loads(line)
            hole = row[9]
            if row[4] in (1, 2) and hole and hole[0] == "ROUND" and len(hole) >= 3 and all(
                abs(value - 0.03937) <= 0.0001 for value in hole[1:3]
            ):
                matches = [
                    pad for pad in by_pin[(str(row[5]), row[4])]
                    if abs(pad["centerX"] - row[6]) < 0.01
                    and abs(pad["centerY"] - row[7]) < 0.01
                ]
                if len(matches) != 1:
                    unmatched += 1
                else:
                    source_hole = matches[0].get("hole") or {}
                    if not source_hole.get("width") and not source_hole.get("height"):
                        row[9] = None
                        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                        fixed += 1
        rows.append(line)
    return "".join(rows).encode("utf-8"), fixed, unmatched


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_epro2", type=Path)
    parser.add_argument("single_board_epro", type=Path)
    parser.add_argument("output_epro", type=Path)
    parser.add_argument("--source-pcb", required=True, help="PCB document UUID from the source editor")
    parser.add_argument("--fail-on-unmatched", action="store_true", help="Refuse to write output when any 1um candidate cannot be uniquely matched")
    args = parser.parse_args()
    try:
        source, pcbs = read_source_pads(args.source_epro2)
        if args.source_pcb not in pcbs:
            raise ValueError("Source PCB UUID does not identify a PCB in the archive")
        rewritten = {}
        fixed = unmatched = 0
        with ZipFile(args.single_board_epro) as original:
            project = json.loads(original.read("project.json"))
            if len(project["pcbs"]) != 1 or len(project["boards"]) != 1:
                raise ValueError("Split the legacy archive into one board before preparing it")
            target_pcb = f"PCB/{next(iter(project['pcbs']))}.epcb"
            for name in original.namelist():
                if name == target_pcb:
                    records = source[args.source_pcb].values()
                elif name.startswith("FOOTPRINT/") and name.endswith(".efoo"):
                    records = source.get(Path(name).stem, {}).values()
                else:
                    continue
                transformed, count, missing = restore_document(original.read(name), records)
                if count:
                    rewritten[name] = transformed
                fixed += count
                unmatched += missing
            if unmatched and args.fail_on_unmatched:
                raise ValueError(f"{unmatched} candidate 1um pad(s) could not be uniquely matched; aborting")
            with args.output_epro.open("xb") as stream:
                with ZipFile(stream, "w", ZIP_DEFLATED) as prepared:
                    for member in original.infolist():
                        data = rewritten.get(member.filename)
                        if data is None:
                            data = original.read(member)
                        prepared.writestr(member.filename, data)
        if unmatched:
            import sys
            print(f"WARNING: {unmatched} candidate 1um pad(s) remained unmatched and were left unchanged.", file=sys.stderr)
        print(json.dumps({"rewritten_pad_records": fixed, "unmatched_candidates": unmatched}))
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
