"""parse_groups：只把真正的群返回，排除个人/临时会话，空标题照常返回。

依据 2026-11-08 真机解密快照（nh-tmp/dtprobe/result4.txt）：
type=2 的 cid=61632057492 是 subType=1 / visible_subdomains='personal' 的双人临时会话，
8 个名字列全空；其余 7 个群名都在 tbconversation.title。
"""
from __future__ import annotations

import os
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from noticehub.receivers.dingtalk_receiver import DingTalkLocalReader, parse_dingtalk_content

_FULL_COLUMNS = ("cid", "title", "memberCount", "type", "subType", "visible_subdomains")
_FULL_DEFS = (
    "cid TEXT, title TEXT, memberCount INTEGER, type INTEGER, "
    "subType INTEGER, visible_subdomains TEXT"
)
_LEGACY_COLUMNS = ("cid", "title", "memberCount", "type")
_LEGACY_DEFS = "cid TEXT, title TEXT, memberCount INTEGER, type TEXT"


def _db_bytes(rows, columns=_FULL_COLUMNS, defs=_FULL_DEFS):
    """造一张明文 tbconversation 表，返回其文件字节（parse_groups 接收的格式）。"""
    fd, name = tempfile.mkstemp(prefix="test-dt-groups-", suffix=".db")
    os.close(fd)
    path = Path(name)
    try:
        con = sqlite3.connect(str(path))
        con.execute(f"CREATE TABLE tbconversation ({defs})")
        con.executemany(
            "INSERT INTO tbconversation (%s) VALUES (%s)"
            % (",".join(columns), ",".join("?" for _ in columns)),
            [tuple(row.get(col, "") for col in columns) for row in rows],
        )
        con.commit()
        con.close()
        return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)


def _cids(rows, **kwargs):
    return [row["cid"] for row in DingTalkLocalReader.parse_groups(_db_bytes(rows, **kwargs))]


class ParseGroupsPersonalFilterTest(unittest.TestCase):
    def test_subtype_1_conversation_is_excluded(self):
        rows = [
            {"cid": "g_real", "title": "项目群", "memberCount": 8, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "61632057492", "title": "", "memberCount": 2, "type": 2, "subType": 1, "visible_subdomains": ""},
        ]
        self.assertEqual(_cids(rows), ["g_real"])

    def test_personal_visible_domain_is_excluded_when_subtype_zero(self):
        rows = [
            {"cid": "g_real", "title": "项目群", "memberCount": 8, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "c_personal", "title": "", "memberCount": 2, "type": 2, "subType": 0, "visible_subdomains": "personal"},
        ]
        self.assertEqual(_cids(rows), ["g_real"])

    def test_empty_title_group_still_returned_with_empty_title(self):
        rows = [
            {"cid": "g_empty", "title": "", "memberCount": 4, "type": 2, "subType": 0, "visible_subdomains": ""},
        ]
        self.assertEqual(
            DingTalkLocalReader.parse_groups(_db_bytes(rows)),
            [{"cid": "g_empty", "title": "", "members": 4}],
        )

    def test_normal_groups_private_type_and_two_member_group_unchanged(self):
        rows = [
            {"cid": "g1", "title": "群一", "memberCount": 8, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "g_two", "title": "两人群", "memberCount": 2, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "g_one", "title": "欢迎试用钉钉群", "memberCount": 1, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "u1", "title": "单聊", "memberCount": 2, "type": 1, "subType": 0, "visible_subdomains": ""},
            {"cid": "u2", "title": "单聊", "memberCount": 2, "type": "single", "subType": 0, "visible_subdomains": ""},
            {"cid": "u3", "title": "单聊", "memberCount": 2, "type": "private", "subType": 0, "visible_subdomains": ""},
        ]
        self.assertEqual(_cids(rows), ["g1", "g_two", "g_one"])

    def test_legacy_schema_without_personal_columns_still_filters_by_type(self):
        rows = [
            {"cid": "g1", "title": "项目群", "memberCount": 8, "type": "2"},
            {"cid": "u1", "title": "单聊", "memberCount": 2, "type": "1"},
        ]
        self.assertEqual(
            DingTalkLocalReader.parse_groups(_db_bytes(rows, columns=_LEGACY_COLUMNS, defs=_LEGACY_DEFS)),
            [{"cid": "g1", "title": "项目群", "members": 8}],
        )

    def test_real_snapshot_eight_rows_filter_to_seven(self):
        # 口径 = 2026-11-08 真机快照 8 条 type=2 会话（result4.txt:10-18）。
        rows = [
            {"cid": "67312386248", "title": "2023级25班", "memberCount": 105, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "49152446729", "title": "904实验室", "memberCount": 36, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "48497936559", "title": "904班家校群", "memberCount": 92, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "50833723101", "title": "工作通知:SCAVS", "memberCount": 3, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "51600222713", "title": "SCAVS", "memberCount": 1, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "49216448318", "title": "工作通知:904班家校群", "memberCount": 3, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "48672941284", "title": "欢迎试用钉钉群", "memberCount": 1, "type": 2, "subType": 0, "visible_subdomains": ""},
            {"cid": "61632057492", "title": "", "memberCount": 2, "type": 2, "subType": 1, "visible_subdomains": "personal"},
        ]
        self.assertEqual(len(rows), 8)  # 先锁原始 8 条口径
        result = DingTalkLocalReader.parse_groups(_db_bytes(rows))
        cids = [row["cid"] for row in result]
        self.assertEqual(len(result), 7)
        self.assertNotIn("61632057492", cids)
        self.assertEqual(cids, [
            "67312386248", "49152446729", "48497936559", "50833723101",
            "51600222713", "49216448318", "48672941284",
        ])


class LocateDbDirTest(unittest.TestCase):
    """钉钉数据重定向：redirectAppData.dat 指向别盘时仍要找到 *_v3 库。"""

    def _make_reader(self):
        reader = object.__new__(DingTalkLocalReader)
        reader._db_dir = None
        return reader

    def _make_v3(self, root: Path) -> Path:
        v3 = root / "profile_v3"
        (v3 / "DBFiles").mkdir(parents=True)
        (v3 / "DBFiles" / "dingtalk.db").write_bytes(b"x")
        (v3 / "user_config").write_bytes(b"x")
        return v3

    def test_redirect_pointer_to_other_drive_is_followed(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            appdata = base / "APPDATA"
            (appdata / "DingTalk").mkdir(parents=True)
            redirected = base / "other-drive" / "ding"
            expected = self._make_v3(redirected)
            (appdata / "DingTalk" / "redirectAppData.dat").write_bytes(
                str(redirected).encode("utf-8")
            )
            with mock.patch.dict(os.environ, {"APPDATA": str(appdata)}, clear=False):
                reader = self._make_reader()
                found = reader._locate_db_dir()
            self.assertEqual(found, expected)
            self.assertEqual(reader._db_dir, expected)

    def test_default_location_still_works_without_pointer(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            appdata = base / "APPDATA"
            expected = self._make_v3(appdata / "DingTalk")
            with mock.patch.dict(os.environ, {"APPDATA": str(appdata)}, clear=False):
                self.assertEqual(self._make_reader()._locate_db_dir(), expected)

    def test_nul_padded_pointer_is_accepted(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            appdata = base / "APPDATA"
            (appdata / "DingTalk").mkdir(parents=True)
            redirected = base / "ding"
            expected = self._make_v3(redirected)
            (appdata / "DingTalk" / "redirectAppData.dat").write_bytes(
                str(redirected).encode("utf-8") + b"\x00" * 8
            )
            with mock.patch.dict(os.environ, {"APPDATA": str(appdata)}, clear=False):
                self.assertEqual(self._make_reader()._locate_db_dir(), expected)


class ParseDingTalkContentTest(unittest.TestCase):
    """图文通知是 contentType=3100 的富文本卡片；只解析纯文本会把真正的通知全丢掉。"""

    @staticmethod
    def _card(attachments):
        return json.dumps({"contentType": 3100, "attachments": attachments}, ensure_ascii=False)

    @staticmethod
    def _payload(*lines):
        items = []
        for index, line in enumerate(lines):
            if index:
                items.append({"type": "newLine"})
            items.append({"type": "text", "data": {"text": line}})
        return json.dumps({"contents": [{"type": "markdown", "text": {"items": items}}]}, ensure_ascii=False)

    def test_plain_text_is_unchanged(self):
        self.assertEqual(
            parse_dingtalk_content(json.dumps({"contentType": 1, "text": "请大家完成作业"}), 1),
            "请大家完成作业",
        )

    def test_rich_card_uses_full_payload_text_not_truncated_desc(self):
        content = self._card([{
            "type": 3100,
            "extension": json.dumps({
                "desc": "【活动通知】四六级实战模拟…",
                "payloadV2": self._payload(
                    "【活动通知】四六级实战模拟活动",
                    "活动时间：11月20日（周五）14:00-15:30",
                    "活动地点：8教309教室",
                ),
            }, ensure_ascii=False),
        }])
        self.assertEqual(
            parse_dingtalk_content(content, 3100),
            "【活动通知】四六级实战模拟活动\n活动时间：11月20日（周五）14:00-15:30\n活动地点：8教309教室",
        )

    def test_rich_card_falls_back_to_desc_when_payload_missing(self):
        content = self._card([{
            "type": 3100,
            "extension": json.dumps({"desc": "填写截止时间11月19号12:00"}, ensure_ascii=False),
        }])
        self.assertEqual(parse_dingtalk_content(content, 3100), "填写截止时间11月19号12:00")

    def test_rich_card_prefers_notice_over_link_card_title(self):
        content = self._card([
            {"type": 3100, "extension": json.dumps({"desc": "领取先进集体奖励金"}, ensure_ascii=False)},
            {"type": 1200, "extension": json.dumps({"replyContent": "腾讯文档-在线表格"}, ensure_ascii=False)},
        ])
        self.assertEqual(parse_dingtalk_content(content, 3100), "领取先进集体奖励金")

    def test_link_card_alone_uses_reply_content(self):
        content = self._card([
            {"type": 1200, "extension": json.dumps({"replyContent": "请查看在线文档"}, ensure_ascii=False)},
        ])
        self.assertEqual(parse_dingtalk_content(content, 3100), "请查看在线文档")

    def test_image_and_malformed_cards_are_skipped(self):
        self.assertEqual(parse_dingtalk_content(json.dumps({"contentType": 2, "filename": "a.png"}), 2), "")
        self.assertEqual(parse_dingtalk_content("not json", 3100), "")
        self.assertEqual(parse_dingtalk_content(self._card([{"type": 3100, "extension": "not json"}]), 3100), "")


if __name__ == "__main__":
    unittest.main()
