import json
import os
import re
import shutil
import sys
import zipfile


RECAPTURE_HINT = "請重新從瀏覽器開發者工具（F12）Network 的 Response 分頁完整複製語意模型的回應，存成 UTF-8 的 .json 後再試一次。"


class ModelFormatError(Exception):
    """檔案能解析成 JSON，但結構不是預期的語意模型。fix 為給使用者的修正建議。"""
    def __init__(self, message: str, fix: str):
        super().__init__(message)
        self.fix = fix


def fail(message: str, fix: str) -> None:
    sys.stdout.flush()
    print(f"錯誤：{message}", file=sys.stderr)
    print(f"怎麼修：{fix}", file=sys.stderr)
    sys.exit(1)


def describe_json_error(e: json.JSONDecodeError) -> tuple[str, str]:
    """把 JSONDecodeError 轉成（錯在哪、怎麼修），只回傳錯誤位置附近的一小段內容。"""
    doc, pos = e.doc, e.pos
    where = f"第 {e.lineno} 行第 {e.colno} 欄（{e.msg}）"
    snippet = doc[max(0, pos - 30):pos + 30]
    context = f"錯誤位置附近內容：{snippet!r}"

    if not doc.strip():
        return "檔案是空的。", RECAPTURE_HINT
    if "…" in snippet or "..." in snippet:
        return (f"內容摻雜了省略號，{where}。{context}",
                "瀏覽器 Preview 分頁會把長內容縮成「…」，請改從 Response 分頁（不是 Preview）複製，" + RECAPTURE_HINT)
    if len(doc.rstrip()) - pos <= 5:
        return (f"JSON 在結尾被截斷，{where}。{context}",
                "Response 沒有複製完整（常見於內容太長被瀏覽器截斷）。改用 Network 請求上的右鍵 → Copy → Copy response，或在 Response 分頁全選後複製，" + RECAPTURE_HINT)
    return (f"JSON 格式錯誤，{where}。{context}",
            "檢查該位置是否混入了非 JSON 文字（例如手動貼上的說明、多貼了一段請求標頭），刪除後再試；若看不出問題，" + RECAPTURE_HINT)


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/*?:"<>| ]', '_', name)


def _join_expression(expr) -> str:
    # TMSL 允許把 DAX 存成逐行陣列
    if isinstance(expr, list):
        return "\n".join(str(line) for line in expr)
    return expr if isinstance(expr, str) else ""


def _column_kind(col: dict) -> str:
    return str(col.get("columnType") or col.get("type") or "").lower()


def is_calculated_column(col: dict) -> bool:
    # 計算表的欄位（CalculatedTableColumn）沒有自己的 DAX，公式在表上
    return _column_kind(col) == "calculated" or bool(col.get("expression"))


def table_expression(table: dict) -> str:
    """計算表的 DAX：通常在 partitions[].source（type=Calculated），也可能直接放在表上。"""
    for part in table.get("partitions", []) or []:
        src = part.get("source") or {}
        kinds = [str(v).lower() for v in (src.get("type"), part.get("type"), part.get("partitionType"), part.get("sourceType"))]
        if "calculated" in kinds:
            return _join_expression(src.get("expression") or part.get("expression") or part.get("queryDefinition"))
    return _join_expression(table.get("expression"))


def parse_model(data: dict) -> tuple[dict, list]:
    """
    接受原始 PBI JSON 或簡化語意格式，回傳 (relationships_dict, tables_list)。
    結構不對時丟 ModelFormatError（管理後台上傳會把 message 與 fix 一起顯示）。

    支援的外層結構：
      A. root.updatedModel.clientDataModel.dataModel  （Power BI refresh export）
      B. root.clientDataModel.dataModel               （舊版 export）
      C. root（直接是 dataModel，簡化語意格式）
    """
    if not isinstance(data, dict):
        raise ModelFormatError(
            f"檔案最外層是 {type(data).__name__}，不是物件（{{...}}）。",
            "可能複製到別的請求。請找回應內容含 tables、relationships 的那個請求；" + RECAPTURE_HINT)

    # 剝掉 updatedModel 外殼（格式 A）
    if isinstance(data.get("updatedModel"), dict):
        data = data["updatedModel"]

    if "clientDataModel" in data:
        data_model = (data["clientDataModel"] or {}).get("dataModel")
        if not isinstance(data_model, dict):
            raise ModelFormatError(
                "有 clientDataModel，但裡面沒有 dataModel。",
                "Response 可能只複製到一部分，" + RECAPTURE_HINT)
        fmt = "raw"
    else:
        data_model = data
        fmt = "semantic"

    if "tables" not in data_model:
        keys = ", ".join(list(data_model.keys())[:10]) or "（無）"
        raise ModelFormatError(
            f"找不到 tables 結構。檔案最外層的鍵為：{keys}",
            "這可能不是語意模型結構的請求。請在 Network 改找端點名含 conceptualschema、model、explore 等、回應含 tables 和 relationships 的請求；" + RECAPTURE_HINT)

    # ── Relationships ─────────────────────────────────────────
    relationships: list = []
    for rel in data_model.get("relationships", []):
        if fmt == "raw":
            from_table = rel.get("fromTableRef", {}).get("name", "")
            to_table   = rel.get("toTableRef",   {}).get("name", "")
            direction_map = {"OneDirection": "Single", "BothDirections": "Both"}
            chunk = {
                "fromTable":            from_table,
                "fromColumn":           rel.get("fromColumnRef", {}).get("name", ""),
                "toTable":              to_table,
                "toColumn":             rel.get("toColumnRef",   {}).get("name", ""),
                "cardinality":          f"{rel.get('fromCardinality','Many')}To{rel.get('toCardinality','One')}",
                "crossFilterDirection": direction_map.get(rel.get("crossFilteringBehavior", "OneDirection"), "Single"),
                "isActive":             rel.get("isActive", True),
            }
        else:
            from_table = rel.get("fromTable", "")
            to_table   = rel.get("toTable",   "")
            chunk = {
                "fromTable":            from_table,
                "fromColumn":           rel.get("fromColumn", ""),
                "toTable":              to_table,
                "toColumn":             rel.get("toColumn", ""),
                "cardinality":          rel.get("cardinality", ""),
                "crossFilterDirection": rel.get("crossFilterDirection", "Single"),
                "isActive":             rel.get("isActive", True),
            }

        if any(n.startswith(("LocalDateTable_", "DateTableTemplate_")) for n in [from_table, to_table]):
            continue
        relationships.append(chunk)

    # ── Tables ────────────────────────────────────────────────
    tables: list = []
    for table in data_model.get("tables", []):
        name = table.get("name", "")
        if name.startswith(("LocalDateTable_", "DateTableTemplate_")):
            continue

        entry = {
            "table":       name,
            "description": table.get("description", ""),
            "columns":     [],
            "measures":    [],
        }
        expr = table_expression(table)
        if expr:
            entry["expression"] = expr
        elif any(_column_kind(c) == "calculatedtablecolumn" for c in table.get("columns", [])):
            entry["isCalculated"] = True  # 確定是計算表，但來源格式裡找不到公式
        for col in table.get("columns", []):
            if col.get("columnType") == "RowNumber":
                continue
            col_entry = {
                "column":      col.get("name"),
                "dataType":    col.get("dataType"),
                "description": col.get("description", ""),
            }
            if is_calculated_column(col):
                col_entry["isCalculated"] = True
                col_entry["expression"] = _join_expression(col.get("expression"))
            entry["columns"].append(col_entry)
        for meas in table.get("measures", []):
            entry["measures"].append({
                "measure":     meas.get("name"),
                "expression":  meas.get("expression", ""),
                "description": meas.get("description", ""),
            })

        if entry["columns"] or entry["measures"]:
            tables.append(entry)

    if not tables:
        raise ModelFormatError(
            "tables 存在，但排除系統自動日期表後沒有任何含欄位或量值的表。",
            "可能抓到的是尚未載入完整結構的回應。請進入「模型檢視／管理關聯」等會載入完整結構的畫面後，" + RECAPTURE_HINT)

    return {"relationships": relationships}, tables


def _write_to_files(relationships: dict, tables: list, output_dir: str) -> None:
    tables_dir = os.path.join(output_dir, "tables")
    rel_path   = os.path.join(output_dir, "relationships.json")

    if os.path.exists(rel_path):
        os.remove(rel_path)
    if os.path.exists(tables_dir):
        shutil.rmtree(tables_dir)
    os.makedirs(tables_dir)

    with open(rel_path, 'w', encoding='utf-8') as f:
        json.dump(relationships, f, ensure_ascii=False, indent=2)
    print(f"關聯性：{len(relationships['relationships'])} 筆 -> {rel_path}")

    for entry in tables:
        path = os.path.join(tables_dir, f"table_{sanitize_filename(entry['table'])}.json")
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(entry, f, ensure_ascii=False, indent=2)
    print(f"資料表：{len(tables)} 張 -> {tables_dir}/")


def _write_zip(output_dir: str, zip_path: str) -> None:
    """只打包 tables/ 與 relationships.json，不含 output 內其他檔案。"""
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.write(os.path.join(output_dir, "relationships.json"), "relationships.json")
        tables_dir = os.path.join(output_dir, "tables")
        for name in sorted(os.listdir(tables_dir)):
            zf.write(os.path.join(tables_dir, name), f"tables/{name}")
    print(f"壓縮檔 -> {zip_path}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')

    usage = "使用方式：python scripts/chunk_model.py <JSON檔案路徑> [--zip]"
    args = [a for a in sys.argv[1:] if a != "--zip"]
    want_zip = "--zip" in sys.argv[1:]
    if len(args) != 1:
        fail("沒有提供檔案路徑，或參數數量不對。", usage)

    input_path = args[0]
    output_dir = os.path.join(os.getcwd(), "output")

    print(f"輸出目錄：{output_dir}")
    print(f"讀取：{input_path}")

    if os.path.isdir(input_path):
        fail(f"給的是資料夾，不是檔案：{input_path}", "請提供語意模型 .json 檔案的完整路徑。")
    try:
        # utf-8-sig：記事本存檔可能帶 BOM
        with open(input_path, 'r', encoding='utf-8-sig') as f:
            raw_data = json.load(f)
    except FileNotFoundError:
        fail(f"找不到檔案：{input_path}", "確認路徑和檔名是否正確（含副檔名 .json），路徑有空白時要加引號。")
    except UnicodeDecodeError as e:
        fail(f"檔案不是 UTF-8 編碼（第 {e.start} 個位元組無法解碼）。",
             "用記事本或 VS Code 開啟該檔，另存新檔時把編碼選為 UTF-8 後再執行一次。")
    except json.JSONDecodeError as e:
        fail(*describe_json_error(e))

    try:
        relationships, tables = parse_model(raw_data)
    except ModelFormatError as e:
        fail(str(e), e.fix)

    _top = raw_data.get("updatedModel", raw_data)
    print(f"格式：{'原始 Power BI' if 'clientDataModel' in _top else '簡化語意模型'}")
    _write_to_files(relationships, tables, output_dir)
    if want_zip:
        stem = os.path.splitext(os.path.basename(input_path))[0]
        _write_zip(output_dir, os.path.join(os.getcwd(), f"{stem}_semantic_model.zip"))

    n_cols = sum(len(t["columns"]) for t in tables)
    n_meas = sum(len(t["measures"]) for t in tables)
    n_rels = len(relationships["relationships"])
    calc_cols = [c for t in tables for c in t["columns"] if c.get("isCalculated")]
    n_calc_tables = sum(1 for t in tables if t.get("expression") or t.get("isCalculated"))
    print(f"摘要：{len(tables)} 張表（計算表 {n_calc_tables} 張）、{n_cols} 個欄位（計算欄位 {len(calc_cols)} 個）、{n_meas} 個量值、{n_rels} 筆關聯（請和預期比對，明顯偏少可能是漏抓）")
    missing = [f"{t['table']}[{c['column']}]" for t in tables for c in t["columns"] if c.get("isCalculated") and not c["expression"]]
    missing += [t["table"] for t in tables if t.get("isCalculated") and not t.get("expression")]
    if missing:
        print(f"提醒：{len(missing)} 個計算欄位／計算表找不到 DAX 公式（例如 {', '.join(missing[:3])}），來源格式可能把公式放在別的欄位名稱，請回報給系統維護者。")
    if n_meas == 0:
        print("提醒：沒有任何量值。若這個模型應該有量值，可能抓到的不是完整結構的請求。")
    if n_rels == 0 and len(tables) > 1:
        print("提醒：有多張表但沒有任何關聯。若模型裡應該有關聯，可能抓到的不是完整結構的請求。")
    print("完成")
