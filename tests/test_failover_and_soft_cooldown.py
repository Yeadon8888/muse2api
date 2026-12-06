"""多账号并发换号等待、账号侧非拒答文本重试与连续异常软冷却回归测试；全程离线。"""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load_app(home: str, name: str):
    os.environ.update(
        MUSE2API_HOME=home,
        MUSE2API_PROFILE_ROOT=home,
        MUSE2API_KEY="test-only",
        MUSE2API_CONCURRENCY="2",
        MUSE2API_FAIL_COOLDOWN_THRESHOLD="2",
        MUSE2API_FAIL_COOLDOWN_SECONDS="300",
        MUSE2API_AUTO_UPDATE="0",
    )
    # 清除缓存的 config/store 模块，保证每个测试用例独立使用自己的临时 home 目录。
    for mod in ("config", "store"):
        sys.modules.pop(mod, None)
    spec = importlib.util.spec_from_file_location(name, ROOT / "app.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_refusal_classification():
    from engine import MuseEngine

    # 真正的政策/地区/安全拒答：必须终止，不换号
    for text in (
        "没生成成功：你所在的国家或地区暂不支持视频生成。",
        "这个内容违反了使用政策，我不能生成。",
        "I cannot generate this content because it violates our content policy.",
        "该内容涉及版权或安全问题，无法按此要求生成。",
        "",
    ):
        assert MuseEngine._is_terminal_refusal(text), f"应判定为终止拒答: {text!r}"

    # 261 真实线上样本（账号历史工作区记忆回复纯文本）：非政策拒答，应允许换号重试
    for text in (
        "恢复后生成前，需核对时长、16:9 比例和画面无文字。",
        "这是该场景的首个版本，暂无 keeper，成片后需先核对 5 秒时长、真 16:9、慢速旋转和无文字再发布。",
        "好的，我先确认一下你的镜头节奏需求。",
    ):
        assert not MuseEngine._is_terminal_refusal(text), f"不应判定为终止拒答: {text!r}"
    print("PASS: terminal policy/region refusals vs retryable account-side prose")


def test_two_accounts_five_concurrent_videos_failover_and_soft_cooldown():
    """复现生产 5 条并发场景：2 个可用号（261 故障 + 262 健康）+ 并发 2。
    失败在 261 上的任务必须真正等待繁忙的 262 释放并完成；261 连败 2 次后进入软冷却，
    后续排队任务不再把流量送进 261，最终 5/5 全部在 262 上完成。"""
    with tempfile.TemporaryDirectory(prefix="m2a-failover-5-") as home:
        app = load_app(home, "failover_5_candidate")
        acc_bad = app.store.add_account({"hatch_sess": "acc-261"}, "261")
        acc_good = app.store.add_account({"hatch_sess": "acc-262"}, "262")
        # 再放一个视频额度冷却中的号，模拟生产账号池
        acc_quota = app.store.add_account({"hatch_sess": "acc-238"}, "238")
        app.store.set_quota_cooldown(acc_quota["id"], "video", seconds=3600)

        calls = []
        calls_lock = threading.Lock()
        bad_errors = [
            app.MuseModelRefusalError(
                "模型未生成媒体，仅返回文本: 恢复后生成前，需核对时长、16:9 比例和画面无文字。",
                retryable=True,
            ),
            app.MuseGenerationError(
                "提示词未成功送达后端（Still sending / Delivery not confirmed），终止等待并重试"
            ),
            app.MuseGenerationError("不应再被频繁命中"),
        ]
        bad_idx = [0]

        def fake_generate(cookies, prompt, **kwargs):
            sess = cookies["hatch_sess"]
            with calls_lock:
                calls.append((prompt, sess))
            if sess == "acc-261":
                time.sleep(0.03)
                with calls_lock:
                    idx = min(bad_idx[0], len(bad_errors) - 1)
                    bad_idx[0] += 1
                    err = bad_errors[idx]
                raise err
            # 262 正常耗时更长，确保 261 失败时 262 仍处于 busy 状态，验证阻塞等待换号
            time.sleep(0.12)
            return {"filename": f"{prompt}.mp4", "size": 100, "kind": "video"}

        results = {}
        errors = {}
        with patch.object(app, "_renew_and_persist",
                          side_effect=lambda aid, **_: app.store.get_account(aid)), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "generate", side_effect=fake_generate), \
             patch.object(app.engine, "reset_thread"), \
             patch.object(app.engine, "close_current_page"), \
             patch.object(app, "_sync_cookies", return_value={}):
            def run_one(idx):
                try:
                    results[idx] = app._run_generation(f"vid-{idx}", "video", timeout=10)
                except Exception as exc:  # noqa: BLE001
                    errors[idx] = exc

            threads = [threading.Thread(target=run_one, args=(i,)) for i in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

        assert not errors, f"5 条任务应全部成功，但出现失败: {errors}"
        assert len(results) == 5, results
        assert all(acc_id == acc_good["id"] for _, acc_id in results.values()), results
        bad_hits = [c for c in calls if c[1] == "acc-261"]
        assert 1 <= len(bad_hits) <= 2, f"261 最多尝试到软冷却阈值(2次)，实际命中 {len(bad_hits)}: {calls}"
        assert app.store.failure_cooldown_remaining(app.store.get_account(acc_bad["id"])) > 0
        assert app.store.failure_cooldown_remaining(app.store.get_account(acc_good["id"])) == 0
        assert len(app.ACCOUNT_POOL.busy_accounts) == 0
        assert not app.GEN_LOCK.locked()
    print("PASS: 5 concurrent videos all completed via failover-wait + soft cooldown")


def test_single_account_failover_does_not_hang():
    """只有 1 个可用号时，失败重试 exclude_ids 必须立即返回 None，绝不干等排队超时。"""
    with tempfile.TemporaryDirectory(prefix="m2a-single-nohang-") as home:
        app = load_app(home, "single_nohang_candidate")
        app.store.add_account({"hatch_sess": "only-one"}, "only")
        calls = []

        def fail_once(cookies, prompt, **kwargs):
            calls.append(cookies["hatch_sess"])
            raise app.MuseGenerationError("Still sending")

        t0 = time.monotonic()
        with patch.object(app, "_renew_and_persist",
                          side_effect=lambda aid, **_: app.store.get_account(aid)), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "generate", side_effect=fail_once), \
             patch.object(app.engine, "reset_thread"), \
             patch.object(app.engine, "close_current_page"):
            try:
                app._run_generation("x", "video", timeout=30)
            except app.MuseGenerationError as exc:
                assert "Still sending" in str(exc)
            else:
                raise AssertionError("单号失败应抛出原始异常")
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"单号重试不应等待超时，实际耗时 {elapsed:.2f}s"
        assert calls == ["only-one"], calls
        assert len(app.ACCOUNT_POOL.busy_accounts) == 0
    print("PASS: single-account pool returns immediately without hanging on exclude_ids")


def test_terminal_refusal_does_not_rotate_or_soft_cool():
    """政策/地区拒答（retryable=False）仍立即终止，不切换备用号也不触发软冷却。"""
    with tempfile.TemporaryDirectory(prefix="m2a-term-refusal-") as home:
        app = load_app(home, "term_refusal_candidate")
        first = app.store.add_account({"hatch_sess": "one"}, "one")
        app.store.add_account({"hatch_sess": "two"}, "two")
        calls = []

        def refuse(cookies, prompt, **kwargs):
            calls.append(cookies["hatch_sess"])
            raise app.MuseModelRefusalError("模型未生成媒体，仅返回文本: 地区不可用", retryable=False)

        with patch.object(app, "_renew_and_persist",
                          side_effect=lambda aid, **_: app.store.get_account(aid)), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "generate", side_effect=refuse), \
             patch.object(app.engine, "reset_thread"), \
             patch.object(app.engine, "close_current_page"):
            try:
                app._run_generation_locked("x", "video", 30, account_id=first["id"],
                                           deadline=time.monotonic() + 30)
            except app.MuseModelRefusalError:
                pass
            else:
                raise AssertionError("应传播拒绝异常")
        assert calls == ["one"], calls
        state = app.store.get_account(first["id"])
        assert int(state.get("consecutive_failures") or 0) == 0
        assert app.store.failure_cooldown_remaining(state) == 0
    print("PASS: terminal refusal does not rotate or accumulate failure cooldown")


def test_all_soft_cooling_degrades_gracefully_and_success_resets():
    """全部账号都进入软冷却时优雅降级继续选最早到期的号，成功后立即清零计数并解除冷却。"""
    with tempfile.TemporaryDirectory(prefix="m2a-all-soft-") as home:
        app = load_app(home, "all_soft_candidate")
        a1 = app.store.add_account({"hatch_sess": "a1"}, "a1")
        a2 = app.store.add_account({"hatch_sess": "a2"}, "a2")
        app.store.record_account_failure(a1["id"], threshold=1, cooldown_seconds=600, note="f1")
        app.store.record_account_failure(a2["id"], threshold=1, cooldown_seconds=120, note="f2")

        picked = app.store.pick_account(exclude_ids=set(), record_use=False)
        assert picked["id"] == a2["id"], f"应优先挑选最早解除软冷却的 a2，实际: {picked}"

        # 通过管理接口或成功后自动解除冷却
        cleared = app.clear_account_failure_cooldown(a1["id"], True)
        assert cleared["cleared"]
        assert app.store.failure_cooldown_remaining(app.store.get_account(a1["id"])) == 0

        # 只有 a2 在软冷却、a1 健康且正忙时：并发模式返回 None 等待 a1，不派给软冷却的 a2
        assert app.store.pick_account(exclude_ids={a1["id"]}, record_use=False) is None
    print("PASS: all-soft-cooling degrades gracefully, clears cleanly, and busy healthy waits")


if __name__ == "__main__":
    test_refusal_classification()
    test_two_accounts_five_concurrent_videos_failover_and_soft_cooldown()
    test_single_account_failover_does_not_hang()
    test_terminal_refusal_does_not_rotate_or_soft_cool()
    test_all_soft_cooling_degrades_gracefully_and_success_resets()
    print("ALL FAILOVER AND SOFT COOLDOWN TESTS PASSED!")
