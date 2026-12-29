#!/usr/bin/env python3
"""將 Google Drive 資料夾內的投顧報告 PDF 依內容重新命名，並搬移到目的資料夾。

命名規則由設定檔的 filename_template 決定，台股預設是
股票代碼-股票名稱-YYYYMM-券商名稱.pdf，美股（brokers_us.yaml）是
股票代碼-YYYYMM-券商名稱.pdf，產業報告（brokers_industry.yaml）是
報告名稱-YYYYMM-券商名稱.pdf。

用法：
    python rename_pdfs.py \
        --source-folder-id <來源資料夾ID> \
        --target-folder-id <目的資料夾ID> \
        [--config brokers_us.yaml] \
        [--dry-run]

需要環境變數 GDRIVE_SA_KEY，內容是 Google service account 的 JSON 金鑰全文。
券商辨識與擷取規則放在同目錄的設定檔：台股是 brokers.yaml，美股是
brokers_us.yaml，產業報告是 brokers_industry.yaml，彼此獨立，之後要支援新
券商只要改對應的設定檔即可。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import unicodedata
from pathlib import Path

import yaml
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

SCOPES = ["https://www.googleapis.com/auth/drive"]
CONFIG_DIR = Path(__file__).parent
DEFAULT_CONFIG = "brokers.yaml"
DEFAULT_TEMPLATE = "{code}-{name}-{yyyymm}-{broker}.pdf"


def get_drive_service():
    raw = os.environ.get("GDRIVE_SA_KEY")
    if not raw:
        sys.exit("環境變數 GDRIVE_SA_KEY 未設定（應該放 service account JSON 金鑰全文）")
    info = json.loads(raw)
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def load_config(config_name: str) -> dict:
    """讀取設定檔。除了 brokers 清單之外，還可以有：
    - filename_template：新檔名格式，可用 {yyyymm} {broker} 加上 extract 底下
      每個規則的名稱（台股是 {code} {name}，產業報告是 {title}），省略時用
      台股的「代碼-名稱-年月-券商」
    - name_aliases：股票名稱對照表，例如 {華擎科技: 華擎}，讓不同券商對同一家
      公司的不同寫法統一成同一個名稱
    - already_named_pattern：符合這個正規表示式的檔名視為「已經改好名」，
      直接略過、不下載 PDF（給來源跟目的是同一個資料夾的情況用，例如美股）
    """
    path = Path(config_name)
    if not path.is_absolute():
        path = CONFIG_DIR / path
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    data.setdefault("filename_template", DEFAULT_TEMPLATE)
    return data


def list_pdfs(service, folder_id: str) -> list[dict]:
    query = f"'{folder_id}' in parents and mimeType='application/pdf' and trashed=false"
    files: list[dict] = []
    page_token = None
    while True:
        resp = (
            service.files()
            .list(
                q=query,
                fields="nextPageToken, files(id, name, parents)",
                pageToken=page_token,
                pageSize=200,
            )
            .execute()
        )
        files.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return files


MAX_PAGES = 2  # 有些券商的股票代碼/名稱標題其實印在第二頁，保守多讀一頁

# 農曆/中文數字月份轉阿拉伯數字，給 date style "cjk_month" 用（例如「九月 04, 2026」）
CJK_MONTH_NUM = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
    "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12,
}


def extract_report_text(service, file_id: str, max_pages: int = MAX_PAGES) -> str:
    import pdfplumber

    request = service.files().get_media(fileId=file_id)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    buf.seek(0)
    with pdfplumber.open(buf) as pdf:
        pages = pdf.pages[:max_pages]
        text = "\n".join(p.extract_text() or "" for p in pages)
    # 用 NFKC 正規化：有些報告（通常是舊版 Word 轉存的 PDF）內嵌字型把常見中文字
    # 對應到「CJK 相容表意文字」這個少見的 Unicode 區塊（例如「復」被存成
    # U+F966 而不是標準的 U+5FA9），這種字元會被 extract.name 的
    # 「一-鿿」字元範圍漏掉導致抓不到股票名稱；NFKC 會把這類相容字元/全形符號
    # 轉回標準字元（全形括號「（）」、全形斜線「／」也會一併轉成半形），
    # 比在每個券商規則裡個別加字元範圍更一勞永逸。
    return unicodedata.normalize("NFKC", text)


def broker_haystack(broker: dict, content_text: str, filename: str) -> str:
    """大多數券商規則是比對 PDF 內容；如果 brokers.yaml 裡該券商設定
    source: filename，就改比對原始檔名（有些券商發出來的檔名本身就已經包含
    股票代碼/名稱/日期，直接從檔名抓比重新解析 PDF 內容更準）。"""
    return filename if broker.get("source") == "filename" else content_text


def detect_broker(content_text: str, filename: str, brokers: list[dict]) -> dict | None:
    """match.contains 任一個關鍵字出現就算命中；另外可以加：
    - requires：這些關鍵字必須「全部」出現（例如產業報告要同時是凱基的報告）
    - excludes：這些關鍵字只要出現一個就不算命中（例如凱基個股規則要避開
      同樣印著 kgi.com 的產業報告，不然會把報告裡提到的某檔股票誤當成主角）
    """
    for broker in brokers:
        haystack = broker_haystack(broker, content_text, filename)
        match = broker["match"]
        if not any(keyword in haystack for keyword in match["contains"]):
            continue
        if not all(keyword in haystack for keyword in match.get("requires", [])):
            continue
        if any(keyword in haystack for keyword in match.get("excludes", [])):
            continue
        return broker
    return None


def parse_date(text: str, date_rule: dict) -> str | None:
    """依 date_rule 裡的 style 解析出報告日期，回傳 YYYYMM，抓不到回傳 None。"""
    match = re.search(date_rule["pattern"], text)
    if not match:
        return None

    style = date_rule.get("style", "slash")
    if style in ("slash", "cjk", "compact"):
        # 三種都是 3 個 group：年、月、日（cjk 分隔符是「年/月/日」，compact 是
        # 像「20260907」這種西元年月日連在一起、沒有分隔符號的格式）
        year, month = match.group(1), match.group(2).zfill(2)
        return f"{year}{month}"
    if style == "roc7":
        # 民國年格式的 7 位數字，例如 1150904 = 民國115年09月04日
        raw = match.group(1)
        roc_year, month = int(raw[:3]), raw[3:5]
        return f"{roc_year + 1911}{month}"
    if style == "cjk_month":
        # 中文數字月份，例如「九月 04, 2026」
        month_name = match.group(1).rstrip("月")
        month = CJK_MONTH_NUM.get(month_name)
        if month is None:
            return None
        year = match.group(3)
        return f"{year}{str(month).zfill(2)}"
    raise ValueError(f"未知的 date style: {style}")


def extract_one(text: str, rule: dict) -> str | None:
    """依 rule 的 pattern 搜尋文字，回傳指定 group 的內容。

    沒指定 group 時，預設用 match.lastindex（該次比對「實際有吃到內容」的
    group），而不是死板地固定用 group(1) —— 這是為了支援用 A|B 兩種寫法涵蓋
    同一券商不同報告子格式的 pattern（例如凱基投顧「動態更新」跟「法說會重點
    摘要」兩種版型的代碼/名稱位置不同，各自的擷取用括號在 A、B 分支各佔一組，
    要抓到的內容永遠在「實際比對成功的那個分支」的 group，而不是固定編號）。
    """
    match = re.search(rule["pattern"], text)
    if not match:
        return None
    if "group" in rule:
        return match.group(rule["group"])
    return match.group(match.lastindex or 1)


def extract_fields(content_text: str, filename: str, broker: dict) -> dict[str, str] | None:
    """依 extract 底下每個規則擷取欄位，回傳 {規則名稱: 內容, ..., "yyyymm": 年月}，
    任何一個抓不到就回傳 None。台股規則是 code、name，美股只有 code（檔名不含
    股票名稱），產業報告是 title；date 一定要有，會轉成 yyyymm。"""
    text = broker_haystack(broker, content_text, filename)
    extract = broker["extract"]

    fields: dict[str, str] = {}
    for key, rule in extract.items():
        if key == "date":
            continue
        value = extract_one(text, rule)
        if value is None:
            return None
        fields[key] = value.strip()

    # date 規則可以用 source 覆寫整個券商預設的來源：例如代碼/名稱在 PDF
    # 內文裡很穩定，但內文完全沒印日期、只有原始檔名裡才有（見台新證券），
    # 這種情況不用整個券商都改成讀檔名，只要 date 這條規則單獨指定
    # source: filename 就好。沒指定的話沿用券商層級的 source（跟 code/name
    # 一樣）。
    date_source = extract["date"].get("source", broker.get("source"))
    date_text = filename if date_source == "filename" else content_text
    yyyymm = parse_date(date_text, extract["date"])
    if yyyymm is None:
        return None

    fields["yyyymm"] = yyyymm
    return fields


def sanitize(part: str) -> str:
    # 報告標題常有冒號、斜線（例如「科技資金的避風港：IPC」，PDF 文字經 NFKC
    # 後變成半形），換回全形保留原意；其餘常見會搞亂檔名的符號直接清掉
    part = part.replace(":", "：").replace("/", "／")
    return re.sub(r'[\\*?"<>|]', "", part).strip()


def build_filename(template: str, fields: dict[str, str], display_name: str) -> str:
    values = {key: sanitize(value) for key, value in fields.items()}
    return template.format(**values, broker=sanitize(display_name))


def move_files(service, file_ids: str, target_folder_id: str, dry_run: bool) -> None:
    ids = [i.strip() for i in file_ids.split(",") if i.strip()]
    print(f"只搬移模式：{len(ids)} 個檔案 -> 資料夾 {target_folder_id}")
    for file_id in ids:
        f = service.files().get(fileId=file_id, fields="id, name, parents").execute()
        parents = f.get("parents", [])
        if target_folder_id in parents:
            print(f"[略過] {f['name']}：已經在目的資料夾")
            continue
        print(f"{f['name']}  搬到目的資料夾")
        if not dry_run:
            service.files().update(
                fileId=file_id,
                addParents=target_folder_id,
                removeParents=",".join(parents),
                fields="id, parents",
            ).execute()
    if dry_run:
        print("這是 dry-run，沒有真的更動 Google Drive 上的任何檔案。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-folder-id", required=True, help="放原始 PDF 的資料夾 ID")
    parser.add_argument("--target-folder-id", required=True, help="改名完要搬過去的資料夾 ID")
    parser.add_argument(
        "--move-file-ids",
        default="",
        help="只把這些檔案（逗號分隔的檔案 ID）搬到目的資料夾，不改名、不看來源資料夾；"
        "用來把搬錯地方的檔案移回去",
    )
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help="券商規則設定檔：台股 brokers.yaml（預設）、美股 brokers_us.yaml、"
        "產業報告 brokers_industry.yaml",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只印出預計的改名結果，不會真的呼叫 Drive API 更動檔案",
    )
    args = parser.parse_args()

    if args.move_file_ids.strip():
        move_files(get_drive_service(), args.move_file_ids, args.target_folder_id, args.dry_run)
        return

    config = load_config(args.config)
    brokers = config["brokers"]
    template = config["filename_template"]
    aliases = config.get("name_aliases") or {}
    already_named = config.get("already_named_pattern")
    # 規則全部都只看檔名的話（例如美股目前只有永豐），就不用下載 PDF 內容
    needs_content = any(b.get("source") != "filename" for b in brokers)
    service = get_drive_service()

    files = list_pdfs(service, args.source_folder_id)
    print(f"設定檔：{args.config}；在來源資料夾找到 {len(files)} 個 PDF")

    ok, skipped, done_before = 0, 0, 0
    for f in files:
        file_id, old_name = f["id"], f["name"]
        if already_named and re.search(already_named, old_name):
            done_before += 1
            continue
        try:
            text = extract_report_text(service, file_id) if needs_content else ""
        except Exception as exc:  # noqa: BLE001
            print(f"[略過] {old_name}：讀取 PDF 內容失敗（{exc}）")
            skipped += 1
            continue

        broker = detect_broker(text, old_name, brokers)
        if broker is None:
            print(f"[略過] {old_name}：沒有任何券商規則命中，可能要在 brokers.yaml 新增規則")
            skipped += 1
            continue

        fields = extract_fields(text, old_name, broker)
        if fields is None:
            print(f"[略過] {old_name}：命中券商「{broker['name']}」但抓不到檔名需要的欄位或日期")
            skipped += 1
            continue

        if "name" in fields:
            fields["name"] = aliases.get(fields["name"], fields["name"])
        new_name = build_filename(template, fields, broker["display_name"])
        print(f"{old_name}  ->  {new_name}")

        if not args.dry_run:
            parents = f.get("parents", [])
            if args.target_folder_id in parents:
                # 來源跟目的是同一個資料夾（例如美股），只改名、不搬移
                service.files().update(
                    fileId=file_id, body={"name": new_name}, fields="id, name"
                ).execute()
            else:
                service.files().update(
                    fileId=file_id,
                    body={"name": new_name},
                    addParents=args.target_folder_id,
                    removeParents=",".join(parents),
                    fields="id, name, parents",
                ).execute()
        ok += 1

    print(f"\n完成：{ok} 個處理成功，{skipped} 個略過，{done_before} 個原本就已改好名。")
    if args.dry_run:
        print("這是 dry-run，沒有真的更動 Google Drive 上的任何檔案。")


if __name__ == "__main__":
    main()
