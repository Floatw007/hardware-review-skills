"""Split a legacy EasyEDA Pro ZIP into KiCad import packages."""
import argparse
import json
from pathlib import Path, PurePosixPath
import re
from zipfile import ZIP_DEFLATED, ZipFile


def resolve_projects(metadata, requested):
    boards = metadata["boards"]
    schematics = metadata["schematics"]
    pcbs = metadata["pcbs"]
    if requested:
        absent = set(requested) - boards.keys()
        if absent:
            raise ValueError(f"Unknown board names: {sorted(absent)}")
    names = dict.fromkeys(requested or boards.keys())
    for name in names:
        pair = boards[name]
        schematic, pcb = pair.get("schematic"), pair.get("pcb")
        if schematic not in schematics or pcb not in pcbs:
            if requested:
                raise ValueError(f"Board {name!r} lacks a paired schematic and PCB")
            print(f"Skipping unpaired board {name!r}")
            continue
        yield name, schematic, pcb


def write_packages(archive, output_dir, projects, metadata):
    members = archive.namelist()
    if len(members) != len(set(members)):
        raise ValueError("The archive contains duplicate member names")
    for member in members:
        path = PurePosixPath(member)
        if path.is_absolute() or ".." in path.parts or "\\" in member or ":" in member:
            raise ValueError(f"Unsafe archive member: {member!r}")
    if not projects:
        raise ValueError("No paired schematic and PCB found")
    plan = []
    used_paths = set()
    for name, schematic, pcb in projects:
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "board"
        if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", stem, re.I):
            stem = f"board-{stem}"
        path = output_dir / f"{stem}.epro"
        if path.name.casefold() in used_paths or path.exists():
            raise ValueError(f"Output exists or has a conflicting name: {path}")
        used_paths.add(path.name.casefold())
        board_file = f"PCB/{pcb}.epcb"
        sheet_prefix = f"SHEET/{schematic}/"
        sheets = metadata["schematics"][schematic]["sheets"]
        if not sheets or board_file not in members or any(
            f"{sheet_prefix}{sheet['id']}.esch" not in members for sheet in sheets
        ):
            raise ValueError(f"Missing PCB or schematic sheets for {name!r}")
        selected = {
            **metadata,
            "boards": {name: metadata["boards"][name]},
            "schematics": {schematic: metadata["schematics"][schematic]},
            "pcbs": {pcb: metadata["pcbs"][pcb]},
        }
        if "panels" in selected:
            selected["panels"] = {}
        plan.append((path, board_file, sheet_prefix, selected))

    output_dir.mkdir(parents=True, exist_ok=True)
    for path, board_file, sheet_prefix, selected in plan:
        with path.open("xb") as file:
            with ZipFile(file, "w", compression=ZIP_DEFLATED) as output:
                output.writestr("project.json", json.dumps(selected, ensure_ascii=False))
                for member in members:
                    if member == "project.json" or member.startswith("PANEL/"):
                        continue
                    if member.startswith("PCB/") and member != board_file:
                        continue
                    if member.startswith("SHEET/") and not member.startswith(sheet_prefix):
                        continue
                    output.writestr(member, archive.read(member))
        print(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output_dir", type=Path, nargs="?")
    parser.add_argument("--board", action="append", help="Exact board name, repeatable")
    parser.add_argument("--list", action="store_true", help="List board names and document IDs")
    args = parser.parse_args()
    if not args.list and args.output_dir is None:
        parser.error("provide OUTPUT_DIR unless using --list")
    try:
        with ZipFile(args.source) as archive:
            if "project.json" not in archive.namelist():
                raise ValueError("Missing legacy project.json. Export as .epro from EasyEDA Pro.")
            metadata = json.loads(archive.read("project.json").decode("utf-8-sig"))
            if args.list:
                for name, pair in metadata["boards"].items():
                    print(f"{name}\t{pair.get('schematic', '')}\t{pair.get('pcb', '')}")
                return
            damaged = archive.testzip()
            if damaged:
                raise ValueError(f"Archive member failed CRC: {damaged}")
            requested = list(resolve_projects(metadata, args.board))
            write_packages(archive, args.output_dir, requested, metadata)
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
