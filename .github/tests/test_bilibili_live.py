# bilibili_live.py 的测试（审计 2026-11-18）。
#
# 跑法（在仓库根）：
#   python3 -I -B -m unittest discover -s .github/tests
# （不加 -t .：.github 不是合法的包名，加了 unittest 会报 Start directory is not importable。）
#
# 只用标准库；不联网：BiliClient.call（所有接口的唯一出口）换成桩，断网也能跑。
# HOME、XDG_*、MIYU_* 都指到临时目录，工作目录也换到临时目录（二维码 PNG 写进当前目录）。
# 放在 .github/tests/ 而不是 tests/：打包会跳过 .github，测试不会进包。

import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "bilibili_live.py"


def load():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("bilibili_live_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Sandbox(unittest.TestCase):
    """每条测试一个临时目录，环境里去掉所有 MIYU_*，网络出口先换成直接失败的桩。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MIYU_", "XDG_"))}
        env.update(HOME=str(root / "home"), XDG_CONFIG_HOME=str(root / "cfg"),
                   XDG_CACHE_HOME=str(root / "xdg-cache"), XDG_STATE_HOME=str(root / "xdg-state"),
                   XDG_DATA_HOME=str(root / "xdg-data"))
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        work = root / "work"
        work.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(work)
        self.root = root
        self.work = work
        self.mod = load()
        self.calls = []

        def no_network(client, base, path, *args, **kwargs):
            self.calls.append(base + path)
            raise AssertionError(f"测试里不该联网：{base + path}")

        self.mod.BiliClient.call = no_network

    def call(self, args):
        """照 main() 跑一次：stdin 喂 JSON，返回 (退出码, 输出)。"""
        out = io.StringIO()
        code = 0
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(args))), redirect_stdout(out):
            try:
                self.mod.main()
            except SystemExit as exc:
                code = exc.code or 0
        return code, out.getvalue()


LONG_QR = "https://www.bilibili.com/" + "a" * 300   # 325 字节，超过版本 10-L 的容量（271 字节）


class QrTooLong(Sandbox):
    # 审计 #179：QRError 直接继承 Exception，不是 ToolError；main() 只接 ToolError。
    # 二维码内容超过版本 10-L 的容量时，QRError 越过 main() 的错误处理，打 traceback，format=json 也拿不到 JSON。
    def test_qr_error_is_tool_error(self):
        try:
            self.mod.qr_png_bytes(LONG_QR)
        except Exception as exc:  # noqa: BLE001 - 要看抛的是哪一类
            error = exc
        else:
            self.fail("超长内容应报错")
        self.assertIsInstance(error, self.mod.ToolError,
                              f"抛的是 {type(error).__name__}（{error}），main() 接不住")
        self.assertIn("过长", str(error))

    # 防改坏（现在就绿）：容量以内的照常出 PNG。
    def test_short_qr_still_works(self):
        self.assertTrue(self.mod.qr_png_bytes("https://www.bilibili.com/" + "a" * 200).startswith(b"\x89PNG"))

    def test_start_verify_with_long_qr_gives_json_error(self):
        # 开播时接口回 60024（要扫码验证），data.qr 超长：op_start 在 raise ToolError 的参数里调
        # write_qr_image 生成验证二维码，QRError 顶掉 ToolError。修好后应照常交 {"ok": false, ...}。
        state = self.root / "state"
        state.mkdir()
        # 新旧两个名字都给（核心现在就是这样给的），不受 #168 影响。
        os.environ["MIYU_STATE_DIR"] = os.environ["MIYU_SCRIPT_STATE_DIR"] = str(state)
        (state / "credentials.json").write_text(
            json.dumps({"cookies": {"SESSDATA": "fake", "bili_jct": "fake", "DedeUserID": "1"}}), encoding="utf-8")
        C = self.mod.BiliClient
        C.nav = lambda client: {"mid": 1, "uname": "测试"}
        C.room_id_by_uid = lambda client, uid: 123
        C.room_info = lambda client, room_id: {"live_status": 0, "area_id": 371, "title": "t",
                                               "parent_area_name": "虚拟主播", "area_name": "虚拟日常"}
        C.live_version = lambda client: {"curr_version": "7.0.0", "build": 1}
        C.start_live = lambda client, room_id, area_v2, version, build: {
            "code": 60024, "message": "需要验证", "data": {"qr": LONG_QR}}
        try:
            code, out = self.call({"command": "start", "format": "json"})
        except Exception as exc:  # noqa: BLE001 - 除了 SystemExit，main() 不该漏出任何异常
            self.fail(f"main() 漏出 {type(exc).__name__}: {exc}（应交 JSON 错误）")
        self.assertEqual(code, 1, out)
        result = json.loads(out)
        self.assertIs(result["ok"], False)
        self.assertEqual(result["command"], "start")
        self.assertIn("error", result)


class UpdateTitle(Sandbox):
    # 改标题失效（2026-12-11 实测）：Room/update 用 platform=pc_link 时接口只回
    # audit_title_status=0「进入审核」、标题不生效（一直是默认标题）；platform=web
    # 回 status=2「先发后审」、标题立刻生效。且接口 code=0 不等于生效，送审中
    # 不能拿请求里的新标题当结果汇报。
    def _login_state(self):
        state = self.root / "state"
        state.mkdir()
        os.environ["MIYU_STATE_DIR"] = str(state)
        (state / "credentials.json").write_text(
            json.dumps({"cookies": {"SESSDATA": "fake", "bili_jct": "fake", "DedeUserID": "1"}}), encoding="utf-8")
        C = self.mod.BiliClient
        C.nav = lambda client: {"mid": 1, "uname": "测试"}
        C.room_id_by_uid = lambda client, uid: 123
        return C

    def test_update_room_uses_web_platform(self):
        seen = {}

        def fake_call(client, base, path, method="GET", params=None, data=None,
                      headers=None, sign=None, raw=False):
            seen.update(path=path, data=dict(data or {}))
            return {"audit_info": {"audit_title_status": 2, "audit_title_reason": "先发后审"}}

        self.mod.BiliClient.call = fake_call
        client = self.mod.BiliClient({"bili_jct": "fake"})
        client.update_room(123, title="新标题")
        self.assertEqual(seen["path"], "/room/v1/Room/update")
        self.assertEqual(seen["data"].get("platform"), "web",
                         f"改标题必须用 platform=web，pc_link 只会进审核不生效：{seen['data']}")
        self.assertEqual(seen["data"].get("title"), "新标题")

    def test_update_pending_audit_not_reported_as_done(self):
        C = self._login_state()
        # 服务器始终是旧标题（标题只是送审）。
        C.room_info = lambda client, room_id: {
            "live_status": 1, "area_id": 371, "title": "旧标题",
            "parent_area_name": "虚拟主播", "area_name": "虚拟日常"}
        C.update_room = lambda client, room_id, title=None, area_id=None: {
            "audit_info": {"audit_title_status": 0, "audit_title_reason": "进入审核",
                           "audit_title": title}}
        code, out = self.call({"command": "update", "title": "新标题", "format": "json"})
        self.assertEqual(code, 0, out)
        data = json.loads(out)["data"]
        self.assertEqual(data["title"], "旧标题")
        self.assertEqual(data["changed"], [])
        self.assertIs(data.get("title_pending_audit"), True)
        self.assertEqual(data.get("requested_title"), "新标题")

    def test_update_applied_reported(self):
        C = self._login_state()
        titles = iter(["旧标题", "新标题"])

        def room_info(client, room_id):
            return {"live_status": 1, "area_id": 371, "title": next(titles, "新标题"),
                    "parent_area_name": "虚拟主播", "area_name": "虚拟日常"}

        C.room_info = room_info
        C.update_room = lambda client, room_id, title=None, area_id=None: {
            "audit_info": {"audit_title_status": 2, "audit_title_reason": "先发后审",
                           "audit_title": title}}
        code, out = self.call({"command": "update", "title": "新标题", "format": "json"})
        self.assertEqual(code, 0, out)
        data = json.loads(out)["data"]
        self.assertEqual(data["title"], "新标题")
        self.assertEqual(data["changed"], ["title"])
        self.assertNotIn("title_pending_audit", data)


class StartTitle(Sandbox):
    # 同 bili-live-hime：标题存在本地，每次开播前都提交一遍（2026-12-24）。
    DEFAULT = "bilibili主播的直播间"

    def setUp(self):
        super().setUp()
        state = self.root / "state"
        state.mkdir()
        os.environ["MIYU_STATE_DIR"] = str(state)
        (state / "credentials.json").write_text(
            json.dumps({"cookies": {"SESSDATA": "fake", "bili_jct": "fake"}}), encoding="utf-8")
        self.room = {"title": self.DEFAULT, "live_status": 0, "area_id": 1062,
                     "parent_area_name": "知识", "area_name": "AI"}
        self.updates = []
        self.update_error = False
        C = self.mod.BiliClient
        C.nav = lambda c: {"mid": 1, "uname": "测试"}
        C.room_id_by_uid = lambda c, uid: 123
        C.room_info = lambda c, rid: dict(self.room)
        C.live_version = lambda c: {"curr_version": "1", "build": 1}

        def update(c, rid, title=None, area_id=None):
            self.updates.append(title)
            if self.update_error:
                raise self.mod.ApiError(-1, "操作太频繁")
            if title:
                self.room["title"] = title
            return {}

        def start(c, *args):
            self.room["live_status"] = 1
            return {"code": 0, "data": {"rtmp": {"addr": "rtmp://x/", "code": "k"}}}

        C.update_room, C.start_live = update, start

    def start(self, **args):
        code, out = self.call({"command": "start", "format": "json", **args})
        self.assertEqual(code, 0, out)
        return json.loads(out)["data"]

    def test_saved_title_submitted_every_start(self):
        self.call({"command": "update", "title": "搞机"})
        self.room["title"] = self.DEFAULT
        self.assertEqual(self.start()["title"], "搞机")
        self.start()
        self.assertEqual(self.updates, ["搞机"] * 3)

    def test_start_title_is_saved(self):
        self.start(title="聊天")
        self.room["title"] = self.DEFAULT
        self.assertEqual(self.start()["title"], "聊天")

    def test_nothing_saved(self):
        self.assertEqual(self.start()["title"], self.DEFAULT)
        self.assertEqual(self.updates, [])

    def test_submit_failure_still_goes_live(self):
        self.call({"command": "update", "title": "搞机"})
        self.room["title"] = self.DEFAULT
        self.update_error = True
        data = self.start()
        self.assertEqual(data["stream_key"], "k")
        self.assertEqual(data["title"], self.DEFAULT)
        self.assertIn("操作太频繁", data["warning"])


if __name__ == "__main__":
    unittest.main()
