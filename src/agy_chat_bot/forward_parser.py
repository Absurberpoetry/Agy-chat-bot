from __future__ import annotations

import datetime as dt
import html
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

_MAX_XML_BYTES = 2 * 1024 * 1024
_MAX_WECHAT_DEPTH = 6
_MAX_WECHAT_NODES = 200
PENDING_FORWARD_PREFIX = "[合并转发聊天记录(待触发解析)"
_UNSAFE_XML_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)


def make_pending_forward_placeholder(title: str = "") -> str:
    clean = _clean_single_line(title, 80) if title else ""
    if clean:
        return f"{PENDING_FORWARD_PREFIX}: {clean}]"
    return f"{PENDING_FORWARD_PREFIX}]"


def has_pending_forward(text: str | None) -> bool:
    return bool(text and PENDING_FORWARD_PREFIX in text)


@dataclass(slots=True)
class ParsedCard:
    """Structured result of parsing a QQ JSON/XML card or multi-message forward."""

    is_multimsg: bool = False
    resid: str = ""
    title: str = ""
    summary: str = ""
    preview_lines: list[str] = field(default_factory=list)
    rendered_text: str = "[卡片消息]"


def _safe_xml_fromstring(raw_xml: str) -> ET.Element | None:
    text = (raw_xml or "").strip()
    if not text or len(text.encode("utf-8", errors="ignore")) > _MAX_XML_BYTES:
        return None
    if _UNSAFE_XML_DECL_RE.search(text):
        return None
    # Strip leading non-XML noise before the first '<'
    lt = text.find("<")
    if lt > 0:
        text = text[lt:]
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        # Some QQ/WeChat payloads HTML-unescape or wrap partial XML; try unescaping once
        unescaped = html.unescape(text)
        if unescaped != text and not _UNSAFE_XML_DECL_RE.search(unescaped):
            lt2 = unescaped.find("<")
            if lt2 > 0:
                unescaped = unescaped[lt2:]
            try:
                return ET.fromstring(unescaped)
            except ET.ParseError:
                return None
        return None


def _clean_single_line(val: Any, max_len: int = 240) -> str:
    s = re.sub(r"\s+", " ", str(val or "")).strip()
    if len(s) > max_len:
        return s[: max_len - 1] + "…"
    return s


def _format_multimsg_preview(title: str, summary: str, preview_lines: list[str]) -> str:
    header_parts = [p for p in (title, summary) if p]
    lines: list[str] = ["[合并转发聊天记录 开始]"]
    if header_parts:
        lines.append(f"来源: {' | '.join(header_parts)}")
    if preview_lines:
        lines.extend(preview_lines)
        lines.append("[注: 完整转发内容拉取未成功，以上为卡片预览摘要]")
    else:
        lines.append("[合并转发消息(无法拉取详细内容)]")
    lines.append("[合并转发聊天记录 结束]")
    return "\n".join(lines)


def _extract_nested_card_meta(obj: dict[str, Any]) -> tuple[str, str, str, str]:
    """Extract (source_tag, title, desc, url) from common QQ Ark JSON share cards."""
    meta = obj.get("meta")
    if not isinstance(meta, dict):
        meta = {}

    source = ""
    title = ""
    desc = ""
    url = ""

    # Common sub-dicts: detail_1 (miniapp/bili/zhihu), news (structmsg/link), music, contact, etc.
    for key in ("detail_1", "news", "detail", "music", "video", "file"):
        sub = meta.get(key)
        if not isinstance(sub, dict):
            continue
        if not source:
            source = _clean_single_line(sub.get("title") if key == "detail_1" else (sub.get("tag") or sub.get("source") or ""), 60)
        if not title:
            if key == "detail_1":
                title = _clean_single_line(sub.get("desc") or sub.get("title") or "", 140)
            else:
                title = _clean_single_line(sub.get("title") or sub.get("name") or sub.get("source") or "", 140)
        if not desc:
            if key == "detail_1":
                desc = _clean_single_line(sub.get("desc") or "", 180)
                if desc == title:
                    desc = ""
            else:
                desc = _clean_single_line(sub.get("desc") or sub.get("summary") or "", 180)
        if not url:
            for ukey in ("qqdocurl", "jumpUrl", "url", "musicUrl", "preview", "docurl"):
                uval = str(sub.get(ukey) or "").strip()
                if uval.startswith(("http://", "https://")):
                    url = uval
                    break

    if not title:
        title = _clean_single_line(obj.get("prompt") or obj.get("desc") or "", 140)
    return source, title, desc, url


def parse_qq_json_card(raw_data: Any) -> ParsedCard:
    """Parse a OneBot `json` segment, detecting `com.tencent.multimsg` forwarded chat records & share cards."""
    obj: dict[str, Any] | None = None
    if isinstance(raw_data, dict):
        obj = raw_data
    elif isinstance(raw_data, str):
        text = raw_data.strip()
        if text:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    obj = parsed
            except json.JSONDecodeError:
                unescaped = html.unescape(text)
                try:
                    parsed = json.loads(unescaped)
                    if isinstance(parsed, dict):
                        obj = parsed
                except json.JSONDecodeError:
                    obj = None

    if not isinstance(obj, dict):
        return ParsedCard(rendered_text="[卡片消息]")

    app_name = str(obj.get("app") or "").strip().lower()
    prompt = _clean_single_line(obj.get("prompt") or obj.get("desc") or "", 120)
    meta = obj.get("meta") if isinstance(obj.get("meta"), dict) else {}
    detail = meta.get("detail") if isinstance(meta.get("detail"), dict) else {}

    resid = str(
        detail.get("resid")
        or detail.get("resId")
        or detail.get("res_id")
        or obj.get("resid")
        or obj.get("resId")
        or ""
    ).strip()
    uniseq = str(detail.get("uniseq") or "").strip()

    is_multimsg = (
        "multimsg" in app_name
        or bool(resid and ("聊天记录" in prompt or "转发" in prompt or isinstance(detail.get("news"), list)))
        or (
            isinstance(detail.get("news"), list)
            and bool(detail.get("source"))
            and ("聊天记录" in str(detail.get("source") or "") or "聊天记录" in prompt)
        )
    )

    if is_multimsg:
        title = _clean_single_line(detail.get("source") or prompt or "群聊的聊天记录", 100)
        summary = _clean_single_line(detail.get("summary") or "", 100)
        preview_lines: list[str] = []
        raw_news = detail.get("news")
        if isinstance(raw_news, list):
            for entry in raw_news[:20]:
                if isinstance(entry, dict):
                    line = _clean_single_line(entry.get("text") or "", 240)
                    if line:
                        preview_lines.append(line)
                elif isinstance(entry, str) and entry.strip():
                    preview_lines.append(_clean_single_line(entry, 240))
        effective_id = resid or uniseq
        return ParsedCard(
            is_multimsg=True,
            resid=effective_id,
            title=title,
            summary=summary,
            preview_lines=preview_lines,
            rendered_text=_format_multimsg_preview(title, summary, preview_lines),
        )

    source, title, desc, url = _extract_nested_card_meta(obj)
    parts: list[str] = []
    if source and source not in title:
        parts.append(source)
    if title:
        parts.append(title)
    if desc and desc not in title:
        parts.append(desc)
    body = " - ".join(parts)
    if url:
        body = f"{body} ({url})" if body else url
    rendered = f"[卡片消息: {body}]" if body else "[卡片消息]"
    return ParsedCard(is_multimsg=False, title=title, summary=desc, rendered_text=rendered)


def parse_qq_xml_card(raw_data: Any) -> ParsedCard:
    """Parse a OneBot `xml` segment, detecting `viewMultiMsg` forwarded chat records & XML share cards."""
    raw_str = str(raw_data or "").strip()
    root = _safe_xml_fromstring(raw_str)
    if root is None:
        return ParsedCard(rendered_text="[卡片消息]")

    action = str(root.attrib.get("action") or "").strip().lower()
    brief = _clean_single_line(root.attrib.get("brief") or "", 120)
    resid = str(
        root.attrib.get("m_resid")
        or root.attrib.get("resid")
        or root.attrib.get("resId")
        or ""
    ).strip()
    url = str(root.attrib.get("url") or "").strip()

    titles = [_clean_single_line("".join(el.itertext()), 220) for el in root.iter("title")]
    titles = [t for t in titles if t]
    summaries = [_clean_single_line("".join(el.itertext()), 160) for el in root.iter("summary")]
    summaries = [s for s in summaries if s]

    is_multimsg = (
        action == "viewmultimsg"
        or bool(resid)
        or "聊天记录" in brief
        or (bool(titles) and "聊天记录" in titles[0])
    )
    if is_multimsg:
        title = titles[0] if titles else (brief or "群聊的聊天记录")
        preview_lines = titles[1:21] if len(titles) > 1 else []
        summary = summaries[0] if summaries else ""
        return ParsedCard(
            is_multimsg=True,
            resid=resid,
            title=title,
            summary=summary,
            preview_lines=preview_lines,
            rendered_text=_format_multimsg_preview(title, summary, preview_lines),
        )

    parts = [p for p in (titles[0] if titles else brief, summaries[0] if summaries else "") if p]
    body = " - ".join(parts)
    if url.startswith(("http://", "https://")):
        body = f"{body} ({url})" if body else url
    rendered = f"[卡片消息: {body}]" if body else "[卡片消息]"
    return ParsedCard(is_multimsg=False, title=titles[0] if titles else brief, rendered_text=rendered)


_WECHAT_DATATYPE_LABELS: dict[str, str] = {
    "2": "[图片]",
    "3": "[语音]",
    "4": "[视频]",
    "5": "[链接]",
    "6": "[位置]",
    "7": "[音乐]",
    "8": "[文件]",
    "10": "[商品/卡片]",
    "11": "[卡片]",
    "14": "[表情]",
    "15": "[视频]",
    "16": "[名片]",
    "17": "[合并转发聊天记录]",
    "19": "[小程序]",
    "21": "[笔记]",
    "22": "[视频号]",
    "33": "[小程序]",
}


def _xml_child_text(el: ET.Element, tag: str) -> str:
    child = el.find(tag)
    if child is None:
        return ""
    return "".join(child.itertext()).strip()


def _render_wechat_recordinfo(
    rec_root: ET.Element,
    *,
    depth: int = 0,
    node_budget: list[int] | None = None,
    fallback_title: str = "",
    max_nodes: int = _MAX_WECHAT_NODES,
    max_depth: int = _MAX_WECHAT_DEPTH,
) -> str:
    indent = "  " * depth
    eff_max_depth = max(1, int(max_depth))
    eff_max_nodes = max(1, int(max_nodes))
    if depth >= eff_max_depth:
        return f"{indent}[合并转发嵌套超过 {eff_max_depth} 层，已截断]"

    budget = node_budget if node_budget is not None else [eff_max_nodes]
    title = _clean_single_line(_xml_child_text(rec_root, "title") or fallback_title, 120)
    datalist = rec_root.find("datalist")
    items = list(datalist.findall("dataitem")) if datalist is not None else list(rec_root.findall("dataitem"))

    lines: list[str] = [f"{indent}[合并转发聊天记录 开始]"]
    if title:
        lines.append(f"{indent}来源: {title}")

    if not items:
        desc = _xml_child_text(rec_root, "desc")
        if desc:
            for dl in desc.splitlines():
                dl_clean = dl.strip()
                if dl_clean:
                    lines.append(f"{indent}{dl_clean}")
        else:
            lines.append(f"{indent}[无详细记录条目]")
        lines.append(f"{indent}[合并转发聊天记录 结束]")
        return "\n".join(lines)

    for item in items:
        if budget[0] <= 0:
            lines.append(f"{indent}[合并转发节点超过 {eff_max_nodes} 条上限，后续已截断]")
            break
        budget[0] -= 1

        dtype = str(item.attrib.get("datatype") or _xml_child_text(item, "datatype") or "1").strip()
        speaker = _clean_single_line(_xml_child_text(item, "sourcename") or "群友", 60)
        ts_str = _clean_single_line(_xml_child_text(item, "sourcetime") or "", 40)
        ts_prefix = f"[{ts_str}] " if ts_str else ""

        datatitle = _clean_single_line(_xml_child_text(item, "datatitle"), 180)
        datadesc = _xml_child_text(item, "datadesc").strip()
        link = _clean_single_line(_xml_child_text(item, "link"), 300)
        datafmt = _clean_single_line(_xml_child_text(item, "datafmt"), 20)

        # Recursive nested WeChat chat record (datatype == 17 or embedded <recordinfo>/<recordxml>)
        nested_rec = item.find("recordinfo")
        if nested_rec is None:
            nested_xml_el = item.find("recordxml")
            if nested_xml_el is not None:
                nested_rec = nested_xml_el.find("recordinfo")
                if nested_rec is None:
                    inner_txt = "".join(nested_xml_el.itertext()).strip()
                    if inner_txt:
                        nested_rec = _safe_xml_fromstring(inner_txt)
        if nested_rec is None and dtype == "17" and datadesc and "<recordinfo" in datadesc:
            nested_rec = _safe_xml_fromstring(datadesc)

        if nested_rec is not None:
            nested_block = _render_wechat_recordinfo(
                nested_rec,
                depth=depth + 1,
                node_budget=budget,
                fallback_title=datatitle,
                max_nodes=eff_max_nodes,
                max_depth=eff_max_depth,
            )
            lines.append(f"{indent}{ts_prefix}{speaker}:")
            lines.append(nested_block)
            continue

        if dtype == "1":
            body = datadesc or datatitle or "[空消息]"
        elif dtype == "8":
            fname = datatitle or "未命名文件"
            body = f"[文件: {fname}]" + (f" ({datafmt})" if datafmt and not fname.lower().endswith(f".{datafmt.lower()}") else "")
        elif dtype in ("5", "19", "33"):
            tag = _WECHAT_DATATYPE_LABELS.get(dtype, "[卡片]")
            info = " - ".join(p for p in (datatitle, _clean_single_line(datadesc, 160)) if p)
            if link:
                info = f"{info} ({link})" if info else link
            body = f"{tag} {info}".strip()
        elif dtype == "6":
            loc = item.find("locitem")
            label = _clean_single_line(_xml_child_text(loc, "poiname") or _xml_child_text(loc, "label"), 120) if loc is not None else datatitle
            body = f"[位置: {label}]" if label else "[位置]"
        else:
            label = _WECHAT_DATATYPE_LABELS.get(dtype, f"[消息类型:{dtype}]")
            extra = datatitle or _clean_single_line(datadesc, 160)
            body = f"{label} {extra}".strip() if extra and extra != label else label

        if "\n" in body:
            body_lines = [bl.strip() for bl in body.splitlines() if bl.strip()]
            if body_lines:
                lines.append(f"{indent}{ts_prefix}{speaker}: {body_lines[0]}")
                for cont in body_lines[1:]:
                    lines.append(f"{indent}  {cont}")
            else:
                lines.append(f"{indent}{ts_prefix}{speaker}: [空消息]")
        else:
            lines.append(f"{indent}{ts_prefix}{speaker}: {body}")

    lines.append(f"{indent}[合并转发聊天记录 结束]")
    return "\n".join(lines)


def parse_wechat_record_xml(
    raw_text: str,
    *,
    depth: int = 0,
    max_nodes: int = _MAX_WECHAT_NODES,
    max_depth: int = _MAX_WECHAT_DEPTH,
) -> str | None:
    """Parse WeChat merged-forward chat record XML (`<recorditem>` / `<recordinfo>` / `<appmsg type=19>`)."""
    text = (raw_text or "").strip()
    if not text or ("<recordinfo" not in text and "<recorditem" not in text and "<appmsg" not in text):
        return None

    root = _safe_xml_fromstring(text)
    if root is None:
        return None

    # Direct <recordinfo>
    if root.tag == "recordinfo":
        return _render_wechat_recordinfo(root, depth=depth, max_nodes=max_nodes, max_depth=max_depth)

    # <msg><appmsg>...</appmsg></msg> or <appmsg>...</appmsg>
    appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    if appmsg is None:
        rec = root.find(".//recordinfo")
        if rec is not None:
            return _render_wechat_recordinfo(rec, depth=depth, max_nodes=max_nodes, max_depth=max_depth)
        return None

    app_type = _xml_child_text(appmsg, "type")
    title = _clean_single_line(_xml_child_text(appmsg, "title"), 120)
    des = _xml_child_text(appmsg, "des").strip()

    rec_item_el = appmsg.find("recorditem")
    if rec_item_el is not None:
        nested_rec = rec_item_el.find("recordinfo")
        if nested_rec is not None:
            return _render_wechat_recordinfo(
                nested_rec,
                depth=depth,
                fallback_title=title,
                max_nodes=max_nodes,
                max_depth=max_depth,
            )
        inner_raw = "".join(rec_item_el.itertext()).strip()
        if inner_raw:
            parsed_inner = _safe_xml_fromstring(inner_raw)
            if parsed_inner is not None:
                rec_node = parsed_inner if parsed_inner.tag == "recordinfo" else parsed_inner.find(".//recordinfo")
                if rec_node is not None:
                    return _render_wechat_recordinfo(
                        rec_node,
                        depth=depth,
                        fallback_title=title,
                        max_nodes=max_nodes,
                        max_depth=max_depth,
                    )

    # Type 19 is WeChat merged chat record; fall back to <des> preview if <recorditem> was stripped
    if app_type == "19" or "聊天记录" in title:
        preview = [ln.strip() for ln in des.splitlines() if ln.strip()][: max(1, int(max_nodes))]
        return _format_multimsg_preview(title or "微信聊天记录", "", preview)

    return None


def parse_wechat_forward_item(
    item: dict[str, Any],
    *,
    depth: int = 0,
    node_budget: list[int] | None = None,
    max_nodes: int = _MAX_WECHAT_NODES,
    max_depth: int = _MAX_WECHAT_DEPTH,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Parse structured WeChat iLink forwarded chat-record items if present in `item_list`.

    Returns `(formatted_text_or_None, extracted_image_meta_list)`.
    """
    if not isinstance(item, dict):
        return None, []

    eff_max_nodes = max(1, int(max_nodes))
    eff_max_depth = max(1, int(max_depth))
    budget = node_budget if node_budget is not None else [eff_max_nodes]
    image_metas: list[dict[str, Any]] = []

    container: dict[str, Any] | None = None
    for key in ("chat_record_item", "forward_item", "record_item", "merge_item", "msg_record_item", "app_msg_item"):
        val = item.get(key)
        if isinstance(val, dict):
            container = val
            break
    if container is None:
        return None, []

    # 1) Check embedded XML fields first
    for xml_key in ("recorditem", "record_xml", "xml", "content", "raw_xml"):
        xval = container.get(xml_key)
        if isinstance(xval, str) and ("<recordinfo" in xval or "<recorditem" in xval or "<appmsg" in xval):
            parsed = parse_wechat_record_xml(xval, depth=depth, max_nodes=eff_max_nodes, max_depth=eff_max_depth)
            if parsed:
                return parsed, image_metas

    # 2) Check structured child list (`record_list`, `item_list`, `messages`, `nodes`, `data_list`)
    raw_list: list[Any] | None = None
    for list_key in ("record_list", "data_list", "item_list", "messages", "nodes"):
        lv = container.get(list_key)
        if isinstance(lv, list) and lv:
            raw_list = lv
            break

    title = _clean_single_line(container.get("title") or container.get("source") or "", 120)
    desc = str(container.get("desc") or container.get("summary") or "").strip()

    if not raw_list:
        if title or desc:
            preview = [ln.strip() for ln in desc.splitlines() if ln.strip()][:eff_max_nodes]
            return _format_multimsg_preview(title or "微信聊天记录", "", preview), image_metas
        return None, []

    indent = "  " * depth
    if depth >= eff_max_depth:
        return f"{indent}[合并转发嵌套超过 {eff_max_depth} 层，已截断]", image_metas

    lines: list[str] = [f"{indent}[合并转发聊天记录 开始]"]
    if title:
        lines.append(f"{indent}来源: {title}")

    for child in raw_list:
        if budget[0] <= 0:
            lines.append(f"{indent}[合并转发节点超过 {eff_max_nodes} 条上限，后续已截断]")
            break
        if not isinstance(child, dict):
            continue
        budget[0] -= 1

        speaker = _clean_single_line(
            child.get("sender_name")
            or child.get("sourcename")
            or child.get("from_user_name")
            or child.get("nickname")
            or child.get("from_user_id")
            or "群友",
            60,
        )
        ts_val = child.get("sourcetime") or child.get("create_time_ms") or child.get("create_time") or ""
        ts_prefix = ""
        if isinstance(ts_val, (int, float)) and ts_val > 0:
            t_sec = float(ts_val) / 1000.0 if float(ts_val) > 1e11 else float(ts_val)
            try:
                ts_prefix = f"[{dt.datetime.fromtimestamp(t_sec).strftime('%Y-%m-%d %H:%M:%S')}] "
            except Exception:
                ts_prefix = ""
        elif isinstance(ts_val, str) and ts_val.strip():
            ts_prefix = f"[{ts_val.strip()}] "

        # Nested forward item
        nested_txt, nested_imgs = parse_wechat_forward_item(
            child,
            depth=depth + 1,
            node_budget=budget,
            max_nodes=eff_max_nodes,
            max_depth=eff_max_depth,
        )
        if nested_txt:
            image_metas.extend(nested_imgs)
            lines.append(f"{indent}{ts_prefix}{speaker}:")
            lines.append(nested_txt)
            continue

        body_parts: list[str] = []
        if isinstance(child.get("text_item"), dict):
            t = str(child["text_item"].get("text") or "").strip()
            if t:
                body_parts.append(t)
        elif isinstance(child.get("text"), str) and child["text"].strip():
            body_parts.append(child["text"].strip())
        elif isinstance(child.get("content"), str) and child["content"].strip():
            body_parts.append(child["content"].strip())

        if isinstance(child.get("image_item"), dict):
            im = child["image_item"]
            media = im.get("media") if isinstance(im.get("media"), dict) else {}
            enc_param = str(media.get("encrypt_query_param") or "").strip()
            full_url = str(media.get("full_url") or "").strip()
            aes_key = str(im.get("aeskey") or media.get("aes_key") or "").strip()
            if enc_param or full_url:
                image_metas.append({"encrypt_query_param": enc_param, "full_url": full_url, "aes_key": aes_key})
            body_parts.append("[图片]")
        if isinstance(child.get("file_item"), dict):
            fname = str(child["file_item"].get("file_name") or "未命名文件").strip()
            body_parts.append(f"[文件: {fname}]")
        if isinstance(child.get("voice_item"), dict):
            transcript = str(child["voice_item"].get("text") or "").strip()
            body_parts.append(f"[语音转文字] {transcript}" if transcript else "[语音]")
        if isinstance(child.get("video_item"), dict):
            body_parts.append("[视频]")

        body = " ".join(p for p in body_parts if p).strip() or "[空消息]"
        lines.append(f"{indent}{ts_prefix}{speaker}: {body}")

    lines.append(f"{indent}[合并转发聊天记录 结束]")
    return "\n".join(lines), image_metas


def format_telegram_forward_prefix(raw_msg: dict[str, Any]) -> str:
    """Extract Telegram forward origin (Bot API 7.x `forward_origin` + legacy fields) as a clean tag."""
    if not isinstance(raw_msg, dict):
        return ""

    source_label = ""
    fwd_date_raw: Any = None

    origin = raw_msg.get("forward_origin")
    if isinstance(origin, dict):
        otype = str(origin.get("type") or "").strip().lower()
        fwd_date_raw = origin.get("date")
        if otype == "user" and isinstance(origin.get("sender_user"), dict):
            u = origin["sender_user"]
            name = " ".join(p for p in (str(u.get("first_name") or "").strip(), str(u.get("last_name") or "").strip()) if p).strip()
            uname = str(u.get("username") or "").strip()
            source_label = name or (f"@{uname}" if uname else str(u.get("id") or "Telegram用户"))
        elif otype == "hidden_user":
            source_label = str(origin.get("sender_user_name") or "隐藏用户").strip()
        elif otype in ("chat", "channel"):
            chat_key = "sender_chat" if otype == "chat" else "chat"
            ch = origin.get(chat_key) if isinstance(origin.get(chat_key), dict) else {}
            ch_title = str(ch.get("title") or ch.get("username") or ch.get("id") or "群聊/频道").strip()
            sig = str(origin.get("author_signature") or "").strip()
            prefix = "频道" if otype == "channel" else "群聊"
            source_label = f"{prefix}:{ch_title}" + (f" ({sig})" if sig else "")
    else:
        fwd_date_raw = raw_msg.get("forward_date")
        if isinstance(raw_msg.get("forward_from_chat"), dict):
            ch = raw_msg["forward_from_chat"]
            ch_title = str(ch.get("title") or ch.get("username") or ch.get("id") or "群聊/频道").strip()
            sig = str(raw_msg.get("forward_signature") or "").strip()
            source_label = f"群聊/频道:{ch_title}" + (f" ({sig})" if sig else "")
        elif isinstance(raw_msg.get("forward_from"), dict):
            u = raw_msg["forward_from"]
            name = " ".join(p for p in (str(u.get("first_name") or "").strip(), str(u.get("last_name") or "").strip()) if p).strip()
            uname = str(u.get("username") or "").strip()
            source_label = name or (f"@{uname}" if uname else str(u.get("id") or "Telegram用户"))
        elif raw_msg.get("forward_sender_name"):
            source_label = str(raw_msg["forward_sender_name"]).strip()

    if not source_label:
        return ""

    time_part = ""
    if isinstance(fwd_date_raw, (int, float)) and fwd_date_raw > 0:
        try:
            time_part = " @ " + dt.datetime.fromtimestamp(float(fwd_date_raw)).strftime("%Y-%m-%d %H:%M")
        except Exception:
            time_part = ""
    return f"[转发自 {source_label}{time_part}]"


def format_forward_timestamp(ts_sec: float, *, now_ts: float | None = None) -> str:
    """Format timestamp inside forwarded records: full date if not today, HH:MM:SS if today."""
    try:
        msg_dt = dt.datetime.fromtimestamp(ts_sec)
        ref_dt = dt.datetime.fromtimestamp(now_ts) if now_ts is not None else dt.datetime.now()
        if msg_dt.date() == ref_dt.date():
            return msg_dt.strftime("%H:%M:%S")
        return msg_dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def summarize_forward_blocks(texts: list[str]) -> dict[str, Any] | None:
    """Extract lightweight metadata (block count, line count, speakers) from expanded forward records."""
    blocks = 0
    speakers: list[str] = []
    seen_speakers: set[str] = set()
    entry_lines = 0
    speaker_re = re.compile(r"^\s*(?:\[[^\]]+\]\s+)?([^:\n]{1,60}):(?:\s|$)")

    for txt in texts:
        if not txt or "[合并转发聊天记录 开始]" not in txt:
            continue
        in_block = 0
        for raw_line in txt.splitlines():
            stripped = raw_line.strip()
            if stripped == "[合并转发聊天记录 开始]":
                if in_block == 0:
                    blocks += 1
                in_block += 1
                continue
            if stripped == "[合并转发聊天记录 结束]":
                in_block = max(0, in_block - 1)
                continue
            if in_block > 0 and stripped and not stripped.startswith(("来源:", "[注:", "[合并转发")):
                m = speaker_re.match(raw_line)
                if m:
                    entry_lines += 1
                    sp = m.group(1).strip()
                    if sp and sp not in seen_speakers:
                        seen_speakers.add(sp)
                        speakers.append(sp)

    if blocks <= 0:
        return None
    return {
        "blocks": blocks,
        "entry_count": entry_lines,
        "speakers": speakers[:12],
        "speaker_count": len(seen_speakers),
    }
