"""读取 QQ 的 nt_msg.db（SQLCipher），输出结构化的消息行（支持分离引用消息 ReplyElement 与视频 VideoElement）。
用法: python3 qq_db_reader6.py <nt_msg.db 路径> [条数]
"""

import json
import os
import re
import sys
import unicodedata

import sqlcipher3

AT_ME_IDS = set()
SELF_UIN = os.environ.get("QQ_SELF_UIN", "1000000003").strip() or "1000000003"
DEFAULT_KEY_FILES = (
    "/root/.qq_db_key",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "qq_db.key"),
)
COPY_HEADER = 1024

VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")


def _resolve_db_key():
    """按优先级读取数据库密钥：QQ_DB_KEY > QQ_DB_KEY_FILE > /root/.qq_db_key (或宿主机 state/qq_db.key)；严禁源码硬编码。"""
    env_key = os.environ.get("QQ_DB_KEY", "")
    if env_key:
        return env_key
    candidates = []
    env_key_file = os.environ.get("QQ_DB_KEY_FILE", "").strip()
    if env_key_file:
        candidates.append(env_key_file)
    candidates.extend(DEFAULT_KEY_FILES)
    for key_file in candidates:
        if key_file and os.path.isfile(key_file):
            try:
                with open(key_file, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                    if val:
                        return val
            except OSError:
                pass
    raise RuntimeError(
        "QQ SQLCipher 数据库密钥未配置：请设置 QQ_DB_KEY / QQ_DB_KEY_FILE 或创建 /root/.qq_db_key (chmod 600)"
    )


def _build_pragmas():
    db_key = _resolve_db_key().replace("'", "''")
    return [
        "PRAGMA cipher_page_size = 4096;",
        "PRAGMA key = '%s';" % db_key,
        "PRAGMA kdf_iter = 4000;",
        "PRAGMA cipher_hmac_algorithm = HMAC_SHA1;",
        "PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;",
    ]


def read_varint(buf, i):
    shift = 0
    val = 0
    while i < len(buf) and shift < 64:
        b = buf[i]
        val |= (b & 0x7F) << shift
        i += 1
        if not b & 0x80:
            return val, i
        shift += 7
    return None, i


def iter_proto_fields(buf):
    """单层迭代 protobuf 字段，返回 (field_num, wire_type, value)。"""
    i = 0
    n = len(buf)
    while i < n:
        key, i = read_varint(buf, i)
        if key is None:
            break
        field = key >> 3
        wire = key & 7
        if wire == 0:
            val, i = read_varint(buf, i)
            if val is None:
                break
            yield field, 0, val
        elif wire == 2:
            ln, i = read_varint(buf, i)
            if ln is None or ln < 0 or i + ln > n:
                break
            data = buf[i:i + ln]
            i += ln
            yield field, 2, data
        elif wire == 5:
            if i + 4 > n:
                break
            yield field, 5, buf[i:i + 4]
            i += 4
        elif wire == 1:
            if i + 8 > n:
                break
            yield field, 1, buf[i:i + 8]
            i += 8
        else:
            break


def is_texty(s):
    if not s or len(s) > 16000:
        return False
    if any(unicodedata.category(ch) == "Cc" and ch not in "\n\r\t" for ch in s):
        return False
    has_letter = any(ch.isalpha() or "\u4e00" <= ch <= "\u9fff" for ch in s)
    if not has_letter:
        return False
    # 排除看起来像 ASCII ID / 十六进制串的
    if s.isascii() and len(s) >= 20 and all(ch.isalnum() or ch in "_-" for ch in s):
        return False
    if s.isascii() and all(ch in "0123456789abcdefABCDEF" for ch in s) and len(s) >= 16:
        return False
    return True


def walk_proto(buf, depth=0, out=None):
    if out is None:
        out = []
    i = 0
    while i < len(buf):
        key, i = read_varint(buf, i)
        if key is None:
            break
        field = key >> 3
        wire = key & 7
        if wire == 0:
            _, i = read_varint(buf, i)
        elif wire == 2:
            ln, i = read_varint(buf, i)
            if ln is None or ln < 0 or i + ln > len(buf):
                break
            data = buf[i:i + ln]
            i += ln
            try:
                s = data.decode("utf-8")
                if is_texty(s):
                    out.append(s)
            except UnicodeDecodeError:
                pass
            if depth < 8 and len(data) > 2:
                walk_proto(data, depth + 1, out)
        elif wire == 5:
            i += 4
        elif wire == 1:
            i += 8
        else:
            break
    return out


def _extract_reply_elem(elem_buf):
    """解析 NTQQ ReplyElement (45002 == 7)，返回 (reply_text, reply_sender_uin)。"""
    reply_sender_uin = ""
    reply_parts = []
    for field, wire, val in iter_proto_fields(elem_buf):
        if field == 47403 and wire == 0 and val:
            reply_sender_uin = str(val)
        elif field == 47423 and wire == 2:
            got_direct = False
            for sf, sw, sv in iter_proto_fields(val):
                if sf == 45101 and sw == 2:
                    s = sv.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n").strip()
                    if s:
                        reply_parts.append(s)
                        got_direct = True
            if not got_direct:
                sub_texts = walk_proto(val)
                sub_txt, _, _ = extract_urls_and_card(sub_texts)
                if sub_txt:
                    reply_parts.append(sub_txt)
    reply_text = "".join(reply_parts).strip()
    return reply_text, reply_sender_uin


def _extract_video_elem(elem_buf):
    """解析 NTQQ VideoElement (45002 == 5)，返回视频元数据字典。"""
    meta = {
        "video_file": "",
        "video_thumb": "",
        "video_duration": 0,
        "video_size": 0,
    }
    for sf, sw, sv in iter_proto_fields(elem_buf):
        if sf == 45402 and sw == 2:
            meta["video_file"] = sv.decode("utf-8", "replace").strip()
        elif sf == 45422 and sw == 2:
            meta["video_thumb"] = sv.decode("utf-8", "replace").strip()
        elif sf == 45410 and sw == 0:
            meta["video_duration"] = int(sv)
        elif sf == 45405 and sw == 0:
            meta["video_size"] = int(sv)
    return meta


_IMG_FILE_RE = re.compile(r"[A-Za-z0-9_\-\.]{8,128}\.(?:jpg|jpeg|png|gif|webp)", flags=re.IGNORECASE)
_MD5_IMG_FILE_RE = re.compile(
    r"(?:[0-9a-f]{32}|[0-9a-f]{16,64}_(?:\d+|thumb|ori))\.(?:jpg|jpeg|png|gif|webp)",
    flags=re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)）]+")


def parse_msg_blob(blob):
    """将 NTQQ [40800] protobuf 按顶层 MsgElement 拆分，结构化解析正文、引用块、视频元信息与图片文件名。"""
    empty_vid = {"video_file": "", "video_thumb": "", "video_duration": 0, "video_size": 0}
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return [], "", "", empty_vid, []

    raw = bytes(blob)
    top_elems = [val for field, wire, val in iter_proto_fields(raw) if field == 40800 and wire == 2]
    if not top_elems:
        return [("raw", s) for s in walk_proto(raw)], "", "", empty_vid, []

    main_segments = []
    pic_files = []
    reply_text = ""
    reply_sender_uin = ""
    video_meta = dict(empty_vid)
    for elem_buf in top_elems:
        elem_type = None
        for field, wire, val in iter_proto_fields(elem_buf):
            if field == 45002 and wire == 0:
                elem_type = val
                break
        if elem_type == 1:
            for sf, sw, sv in iter_proto_fields(elem_buf):
                if sf == 45101 and sw == 2:
                    s = sv.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
                    if s:
                        main_segments.append(("text", s))
        elif elem_type == 2:
            got_pic = False
            for sf, sw, sv in iter_proto_fields(elem_buf):
                if sf == 45402 and sw == 2:
                    s = sv.decode("utf-8", "replace").strip()
                    if s:
                        if s not in pic_files:
                            pic_files.append(s)
                        got_pic = True
            if not got_pic:
                for cand in walk_proto(elem_buf):
                    c_trim = cand.strip()
                    if _IMG_FILE_RE.fullmatch(c_trim):
                        if c_trim not in pic_files:
                            pic_files.append(c_trim)
        elif elem_type == 3:
            # FileElement：若对方以“文件”形式发送了视频（.mp4/.mov 等），也识别为视频附件
            file_name = ""
            file_size = 0
            for sf, sw, sv in iter_proto_fields(elem_buf):
                if sf == 45402 and sw == 2:
                    file_name = sv.decode("utf-8", "replace").strip()
                elif sf == 45405 and sw == 0:
                    file_size = int(sv)
            if file_name and file_name.lower().endswith(VIDEO_EXTS):
                if not video_meta["video_file"]:
                    video_meta["video_file"] = file_name
                    video_meta["video_size"] = file_size
            else:
                for s in walk_proto(elem_buf):
                    main_segments.append(("raw", s))
        elif elem_type == 5:
            vm = _extract_video_elem(elem_buf)
            if not video_meta["video_file"] and vm["video_file"]:
                video_meta["video_file"] = vm["video_file"]
            if not video_meta["video_thumb"] and vm["video_thumb"]:
                video_meta["video_thumb"] = vm["video_thumb"]
            if not video_meta["video_duration"] and vm["video_duration"]:
                video_meta["video_duration"] = vm["video_duration"]
            if not video_meta["video_size"] and vm["video_size"]:
                video_meta["video_size"] = vm["video_size"]
        elif elem_type == 6:
            face_text = ""
            face_id = None
            for sf, sw, sv in iter_proto_fields(elem_buf):
                if sf == 47602 and sw == 2:
                    face_text = sv.decode("utf-8", "replace").strip()
                elif sf == 47601 and sw == 0:
                    face_id = sv
            if face_text:
                main_segments.append(("text", face_text))
            elif face_id is not None:
                main_segments.append(("text", f"[QQ表情:{face_id}]"))
        elif elem_type == 7:
            rt, ru = _extract_reply_elem(elem_buf)
            if rt and not reply_text:
                reply_text = rt
            if ru and not reply_sender_uin:
                reply_sender_uin = ru
        elif elem_type == 8:
            continue
        else:
            for s in walk_proto(elem_buf):
                main_segments.append(("raw", s))

    return main_segments, reply_text, reply_sender_uin, video_meta, pic_files


def extract_urls_images_and_card(segments, extra_image_files=None):
    """提取正文文本、全部图片文件名列表（不截断多图）与链接列表；绝不吞掉纯文本 JSON/XML/图片文件名。"""
    urls = []
    card_parts = []
    img_files = []
    text_parts = []

    for f in extra_image_files or []:
        sf = str(f or "").strip()
        if sf and sf not in img_files:
            img_files.append(sf)

    def _walk_json(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if isinstance(v, str):
                    if kl in ("jumpurl", "qqdocurl", "url", "jp", "preview", "docurl") and v.startswith(("http://", "https://")):
                        if v not in urls:
                            urls.append(v)
                    elif kl in ("title", "desc", "prompt") and 1 <= len(v) <= 200:
                        if v not in card_parts:
                            card_parts.append(v)
                else:
                    _walk_json(v)
        elif isinstance(obj, list):
            for it in obj:
                _walk_json(it)

    for seg in segments:
        if isinstance(seg, tuple) and len(seg) == 2 and seg[0] in ("text", "raw"):
            seg_kind, raw_seg = seg
        else:
            seg_kind, raw_seg = "plain", str(seg)

        if seg_kind == "text":
            s = raw_seg.replace("\r\n", "\n").replace("\r", "\n")
            if not s:
                continue
            for u in _URL_RE.findall(s):
                if u not in urls:
                    urls.append(u)
            text_parts.append(s)
            continue

        s = raw_seg.replace("\r\n", "\n").replace("\r", "\n").strip("\t")
        s_trim = s.strip()
        if (
            not s_trim
            or re.fullmatch(r"nt_\d+", s_trim)
            or re.fullmatch(r"u_[A-Za-z0-9_-]{12,}", s_trim)
            or "/download?appid=" in s_trim
            or "multimedia.nt.qq.com.cn" in s_trim
        ):
            continue
        if seg_kind == "raw" and _IMG_FILE_RE.fullmatch(s_trim):
            if s_trim not in img_files:
                img_files.append(s_trim)
            continue
        if seg_kind == "plain" and _MD5_IMG_FILE_RE.fullmatch(s_trim):
            if s_trim not in img_files:
                img_files.append(s_trim)
            continue
        if s_trim.startswith("{") and s_trim.endswith("}"):
            try:
                j = json.loads(s_trim)
            except Exception:
                j = None
            if isinstance(j, dict):
                is_qq_ark = (
                    ("app" in j and ("meta" in j or "view" in j or "prompt" in j))
                    or ("bizsrc" in j)
                )
                if is_qq_ark:
                    before_u, before_c = len(urls), len(card_parts)
                    _walk_json(j)
                    if len(urls) > before_u or len(card_parts) > before_c or ("app" in j and "meta" in j):
                        continue
        if s_trim.startswith("<?xml"):
            is_qq_xml_card = "<msg" in s_trim and any(
                k in s_trim for k in ("serviceID=", "templateID=", "brief=", "action=")
            )
            if is_qq_xml_card:
                before_u, before_c = len(urls), len(card_parts)
                for m in re.findall(r'(?:brief|title)=["\']([^"\']{1,200})["\']', s_trim):
                    mv = m.strip()
                    if mv and mv not in card_parts:
                        card_parts.append(mv)
                for u in _URL_RE.findall(s_trim):
                    if u not in urls:
                        urls.append(u)
                if len(urls) > before_u or len(card_parts) > before_c:
                    continue
        for u in _URL_RE.findall(s):
            if u not in urls:
                urls.append(u)
        if text_parts and s == text_parts[-1]:
            continue
        text_parts.append(s)

    text = "".join(text_parts).strip()
    if not text and card_parts:
        text = " | ".join(card_parts[:3])
    return text, img_files, urls


def extract_urls_and_card(segments):
    """向后兼容的单图签名包装：返回 (text, first_img_file, urls)。"""
    text, img_files, urls = extract_urls_images_and_card(segments)
    return text, (img_files[0] if img_files else ""), urls


def fmt_time(ts):
    import datetime
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def open_db(path):
    conn = sqlcipher3.connect(path, isolation_level=None)
    for p in _build_pragmas():
        conn.execute(p)
    conn.execute("SELECT count(*) FROM sqlite_master;").fetchone()
    return conn


def load_at_me_ids(conn):
    """group_at_me_msg 保存了 @我的 消息 [40001] = 消息 id。"""
    try:
        rows = conn.execute("SELECT [40001] FROM group_at_me_msg;").fetchall()
        return {str(r[0]) for r in rows if r and r[0] is not None}
    except Exception:
        return set()


def rows_to_messages(conn, table, kind, limit, at_me_ids=None):
    effective_at_me = AT_ME_IDS if at_me_ids is None else at_me_ids
    cols = [40001, 40003, 40010, 40011, 40012, 40020, 40021, 40027, 40030, 40033, 40050, 40090, 40093, 40800]
    sel = ",".join("[%d]" % c for c in cols)
    sql = "SELECT %s FROM %s ORDER BY [40050] DESC LIMIT ?" % (sel, table)
    cur = conn.execute(sql, (limit,))
    out = []
    for row in cur.fetchall():
        d = dict(zip(cols, row))
        blob = d.get(40800)
        texts, reply_text, reply_sender_uin, video_meta, pic_files = parse_msg_blob(blob)
        text, image_files, urls = extract_urls_images_and_card(texts, extra_image_files=pic_files)
        image_file = image_files[0] if image_files else ""
        video_file = video_meta.get("video_file", "")
        video_thumb = video_meta.get("video_thumb", "")
        video_duration = int(video_meta.get("video_duration", 0) or 0)
        video_size = int(video_meta.get("video_size", 0) or 0)
        if kind == "group":
            chat_id = str(d.get(40021) or d.get(40027) or "")
            chat_uin = chat_id
            sender = d.get(40020) or ""
            sender_uin = str(d.get(40033) or "")
            name = d.get(40090) or d.get(40093) or ""
        else:
            # c2c: [40020] 发送者 uid, [40021] 对端 uid, [40030] 对端 uin, [40033] 发送者 uin
            sender = d.get(40020) or ""
            peer = d.get(40021) or sender
            chat_id = peer
            chat_uin = str(d.get(40030) or "")
            sender_uin = str(d.get(40033) or "")
            name = d.get(40090) or ""
        if d.get(40011) == 5 and not image_file and not urls and not video_file and not video_thumb:
            text = ""
        at_me = kind == "group" and str(d.get(40001)) in effective_at_me
        mtype = "text"
        if image_file:
            mtype = "image"
        elif video_file or video_thumb:
            mtype = "video"
        elif urls and not text:
            mtype = "link"
        elif not text:
            mtype = "other"
        out.append({
            "kind": kind,
            "chat_id": chat_id,
            "chat_uin": str(chat_uin),
            "sender": sender,
            "sender_uin": str(sender_uin),
            "sender_name": name,
            "direction": "out" if str(sender_uin) == SELF_UIN else "in",
            "time": fmt_time(d.get(40050)) if d.get(40050) else "",
            "ts": d.get(40050),
            "msg_id": str(d.get(40001)),
            "type": mtype,
            "at_me": bool(at_me),
            "text": text,
            "reply_text": reply_text,
            "reply_sender_uin": reply_sender_uin,
            "image_file": image_file,
            "image_files": image_files,
            "video_file": video_file,
            "video_thumb": video_thumb,
            "video_duration": video_duration,
            "video_size": video_size,
            "urls": urls,
        })
    return out


def main():
    if len(sys.argv) < 2:
        print("usage: qq_db_reader6.py <db> [limit]", file=sys.stderr)
        return 2
    path = sys.argv[1]
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    conn = open_db(path)
    at_me_ids = load_at_me_ids(conn)
    msgs = []
    msgs += rows_to_messages(conn, "c2c_msg_table", "c2c", limit, at_me_ids=at_me_ids)
    msgs += rows_to_messages(conn, "group_msg_table", "group", limit, at_me_ids=at_me_ids)
    msgs.sort(key=lambda m: m.get("ts") or 0)
    for m in msgs:
        print(json.dumps(m, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
