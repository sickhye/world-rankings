#!/usr/bin/env python3
import json
import posixpath
import re
import unicodedata
import zipfile
from datetime import date
from io import BytesIO
from pathlib import Path
from urllib.request import Request, urlopen
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "site" / "data"
WORKBOOK_URL = "https://stat.link/mrq53f"
NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
RELATIONSHIP_NAMESPACE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_RELATIONSHIP_NAMESPACE = "http://schemas.openxmlformats.org/package/2006/relationships"

TABLES = {
    "pisa-science": {
        "sheet": "Table I.B1.2a.36",
        "year_columns": {
            "2006": "B",
            "2009": "D",
            "2012": "F",
            "2015": "H",
            "2018": "J",
            "2022": "L",
            "2025": "N",
        },
    },
    "pisa-reading": {
        "sheet": "Table I.B1.2a.37",
        "year_columns": {
            "2000": "B",
            "2003": "D",
            "2006": "F",
            "2009": "H",
            "2012": "J",
            "2015": "L",
            "2018": "N",
            "2022": "P",
            "2025": "R",
        },
    },
    "pisa-math": {
        "sheet": "Table I.B1.2a.38",
        "year_columns": {
            "2003": "B",
            "2006": "D",
            "2009": "F",
            "2012": "H",
            "2015": "J",
            "2018": "L",
            "2022": "N",
            "2025": "P",
        },
    },
}

ENTITY_CODE_OVERRIDES = {
    "bsjzchina": "CN",
    "chinesetaipei": "TW",
    "dushanbetajikistan": "TJ",
    "hongkongchina": "HK",
    "kyrgyzstan": "KG",
    "korea": "KR",
    "kosovo": "XK",
    "kurdistanregioniraq": "IQ",
    "macaochina": "MO",
    "palestinianauthority": "PS",
    "ukrainianregions17of27": "UA",
}

NON_COUNTRY_ROWS = {
    "oecdaverage",
    "oecdaverage23",
    "oecdaverage35",
}

ENTITY_DISPLAY_NAMES = {
    "bsjzchina": "中国（北京・上海・江蘇・浙江）",
    "chinesetaipei": "チャイニーズ・タイペイ",
    "dushanbetajikistan": "タジキスタン（ドゥシャンベ）",
    "hongkongchina": "香港（中国）",
    "kurdistanregioniraq": "イラク（クルディスタン地域）",
    "macaochina": "マカオ（中国）",
    "ukrainianregions17of27": "ウクライナ（参加した17地域）",
}


def normalize_name(value):
    ascii_name = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", ascii_name.casefold())


def fetch_workbook():
    request = Request(WORKBOOK_URL, headers={"User-Agent": "world-rankings-pisa-data-builder"})
    with urlopen(request, timeout=120) as response:
        return response.read()


def country_codes():
    population = json.loads((DATA_DIR / "population.json").read_text(encoding="utf-8"))
    latest_year = max(population["years"], key=int)
    codes = {
        normalize_name(row["english"]): row["code"]
        for row in population["years"][latest_year]["ranks"]
    }
    codes.update(ENTITY_CODE_OVERRIDES)
    return codes


def workbook_sheets(workbook):
    workbook_xml = ElementTree.fromstring(workbook.read("xl/workbook.xml"))
    relationships = ElementTree.fromstring(workbook.read("xl/_rels/workbook.xml.rels"))
    relationship_map = {
        relation.attrib["Id"]: relation.attrib["Target"]
        for relation in relationships.findall(
            f"{{{PACKAGE_RELATIONSHIP_NAMESPACE}}}Relationship"
        )
    }
    sheets = {}
    for sheet in workbook_xml.findall(f".//{{{NAMESPACE}}}sheet"):
        relation_id = sheet.attrib[f"{{{RELATIONSHIP_NAMESPACE}}}id"]
        target = relationship_map[relation_id]
        sheets[sheet.attrib["name"]] = (
            target.lstrip("/")
            if target.startswith("/")
            else posixpath.normpath(posixpath.join("xl", target))
        )
    return sheets


def shared_strings(workbook):
    root = ElementTree.fromstring(workbook.read("xl/sharedStrings.xml"))
    return [
        "".join(node.text or "" for node in item.iter(f"{{{NAMESPACE}}}t"))
        for item in root
    ]


def cell_value(cell, strings):
    value = cell.find(f"{{{NAMESPACE}}}v")
    if value is None:
        return None
    if cell.attrib.get("t") == "s":
        return strings[int(value.text)]
    return value.text


def parse_table(workbook, sheet_path, columns, strings, codes):
    root = ElementTree.fromstring(workbook.read(sheet_path))
    years = {}
    for row in root.findall(f".//{{{NAMESPACE}}}sheetData/{{{NAMESPACE}}}row"):
        cells = {
            re.match(r"[A-Z]+", cell.attrib["r"]).group(): cell
            for cell in row.findall(f"{{{NAMESPACE}}}c")
        }
        name_cell = cells.get("A")
        if name_cell is None:
            continue
        raw_name = cell_value(name_cell, strings)
        if not isinstance(raw_name, str):
            continue
        marked_for_caution = raw_name.endswith("*")
        english_name = raw_name.rstrip("*").strip()
        normalized_name = normalize_name(english_name)
        if normalized_name in NON_COUNTRY_ROWS:
            continue
        code = codes.get(normalized_name)

        for year, column in columns.items():
            score_cell = cells.get(column)
            if score_cell is None:
                continue
            raw_score = cell_value(score_cell, strings)
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                continue
            if code is None:
                raise ValueError(f"Unmapped PISA entity with a score: {english_name}")
            years.setdefault(year, []).append({
                "code": code,
                "english": english_name,
                "value": int(score) if score.is_integer() else score,
                **({"displayName": ENTITY_DISPLAY_NAMES[normalized_name]}
                   if normalized_name in ENTITY_DISPLAY_NAMES else {}),
                **({"caution": True} if marked_for_caution and year == "2025" else {}),
            })

    ranked_years = {}
    for year, entries in sorted(years.items(), key=lambda item: int(item[0])):
        entries.sort(key=lambda entry: (-entry["value"], entry["english"].casefold()))
        codes_in_year = [entry["code"] for entry in entries]
        if len(codes_in_year) != len(set(codes_in_year)):
            raise ValueError(f"Duplicate flag codes in PISA {year} table {sheet_path}")
        ranked_years[year] = {
            "status": "published",
            "ranks": [
                {"rank": rank, **entry}
                for rank, entry in enumerate(entries, start=1)
            ],
        }
    return ranked_years


def main():
    catalog = json.loads((DATA_DIR / "datasets.json").read_text(encoding="utf-8"))
    codes = country_codes()
    workbook_bytes = fetch_workbook()
    with zipfile.ZipFile(BytesIO(workbook_bytes)) as workbook:
        sheets = workbook_sheets(workbook)
        strings = shared_strings(workbook)
        for dataset_id, table in TABLES.items():
            sheet = table["sheet"]
            archive = {
                "source": WORKBOOK_URL,
                "table": sheet,
                "retrieved": date.today().isoformat(),
                "years": parse_table(
                    workbook,
                    sheets[sheet],
                    table["year_columns"],
                    strings,
                    codes,
                ),
            }
            destination = DATA_DIR / catalog["datasets"][dataset_id]["file"]
            destination.write_text(
                json.dumps(archive, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            summary = {
                year: len(data["ranks"])
                for year, data in archive["years"].items()
            }
            print(f"{dataset_id}: {summary}")


if __name__ == "__main__":
    main()
