"""PairingSession unit tests with a fake monotonic clock."""
import os, re, shutil, sys, tempfile, threading
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import agent as A

tmpdir = tempfile.mkdtemp(prefix="pulse_pair_sess_")
A.LOG_PATH = os.path.join(tmpdir, "test.log")

try:
    now = [1000.0]
    clock = lambda: now[0]
    sess = A.PairingSession(clock=clock)

    # 1. Idle state before start()
    assert sess.status() == (False, 0)
    st, body = sess.redeem("1234")
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)

    # 2. start() mints zero-padded 4-digit PIN from secrets.randbelow(10000)
    real_randbelow = A.secrets.randbelow
    seen_bounds = []
    def fixed_randbelow(n):
        seen_bounds.append(n)
        return 42  # must zero-pad to "0042"
    A.secrets.randbelow = fixed_randbelow
    try:
        code, ttl = sess.start()
        assert seen_bounds == [10000], seen_bounds
        assert code == "0042" and ttl == 120, (code, ttl)
    finally:
        A.secrets.randbelow = real_randbelow

    # Random sampling produces 4 ASCII digits across many calls (including leading zeros)
    sample_sess = A.PairingSession(clock=clock)
    codes = [sample_sess.start()[0] for _ in range(200)]
    assert all(isinstance(c, str) and re.fullmatch(r"[0-9]{4}", c) for c in codes)
    assert len(set(codes)) > 100  # CSPRNG, not constant

    # 3. status() countdown in 1..120 else 0, ceiling semantics, exact expiry boundary
    assert sess.status() == (True, 120)
    now[0] = 1000.001
    assert sess.status() == (True, 120)
    now[0] = 1001.0
    assert sess.status() == (True, 119)
    now[0] = 1060.2
    assert sess.status() == (True, 60)
    now[0] = 1119.001
    assert sess.status() == (True, 1)
    now[0] = 1119.999
    assert sess.status() == (True, 1)
    # Exact boundary now == expiresAt -> inactive, clears PIN
    now[0] = 1120.0
    assert sess.status() == (False, 0)
    st, body = sess.redeem("0042")
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)

    # 4. Match consumes PIN (one-shot)
    now[0] = 2000.0
    code, ttl = sess.start()
    assert ttl == 120 and sess.status() == (True, 120)
    st, body = sess.redeem(code)
    assert st == 200 and body == {"ok": True}, (st, body)
    assert sess.status() == (False, 0)
    # Immediate replay fails with 403
    st, body = sess.redeem(code)
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)

    # 5. Wrong attempts 1..4 -> 401 with remainingAttempts 4..1, then valid code still works
    now[0] = 3000.0
    code, _ = sess.start()
    wrong = "9999" if code != "9999" else "0000"
    for expected_rem in (4, 3, 2, 1):
        st, body = sess.redeem(wrong)
        assert st == 401 and body == {
            "ok": False,
            "error": "invalid pairing code",
            "remainingAttempts": expected_rem,
        }, (expected_rem, st, body)
        assert sess.status()[0] is True
    # 5th attempt with the right code still succeeds and consumes
    st, body = sess.redeem(code)
    assert st == 200 and body == {"ok": True}, (st, body)
    assert sess.status() == (False, 0)

    # 6. 5th wrong attempt -> clear PIN + 60 s cooldown + 429; check order during & after cooldown
    now[0] = 4000.0
    code, _ = sess.start()
    wrong = "8888" if code != "8888" else "1111"
    for expected_rem in (4, 3, 2, 1):
        st, body = sess.redeem(wrong, client_ip="192.168.1.55")
        assert st == 401 and body["remainingAttempts"] == expected_rem, (st, body)

    # 5th wrong triggers lockout at t=4010.0
    now[0] = 4010.0
    st, body = sess.redeem(wrong, client_ip="192.168.1.55")
    assert st == 429 and body == {
        "ok": False,
        "error": "too many attempts",
        "retryAfter": 60,
    }, (st, body)
    # PIN cleared and status inactive during cooldown
    assert sess.status() == (False, 0)

    # During cooldown: cooldown check runs BEFORE "pairing not active" (even with old code)
    now[0] = 4010.1
    st, body = sess.redeem(code)
    assert st == 429 and body == {
        "ok": False,
        "error": "too many attempts",
        "retryAfter": 60,
    }, (st, body)

    now[0] = 4040.5  # 29.5 s remaining -> ceil = 30
    st, body = sess.redeem(wrong)
    assert st == 429 and body == {
        "ok": False,
        "error": "too many attempts",
        "retryAfter": 30,
    }, (st, body)

    now[0] = 4069.9  # 0.1 s remaining -> ceil = 1
    st, body = sess.redeem(wrong)
    assert st == 429 and body == {
        "ok": False,
        "error": "too many attempts",
        "retryAfter": 1,
    }, (st, body)

    # At exact cooldown end (4010 + 60 = 4070.0): cooldown is over, PIN was cleared -> 403
    now[0] = 4070.0
    st, body = sess.redeem(code)
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)

    # 7. start() during cooldown or after partial failures resets failures and cooldown
    now[0] = 5000.0
    code1, _ = sess.start()
    w1 = "7777" if code1 != "7777" else "2222"
    for _ in range(5):
        sess.redeem(w1)
    assert sess.redeem(w1)[0] == 429
    now[0] = 5005.0
    code2, ttl2 = sess.start()
    assert ttl2 == 120 and sess.status() == (True, 120)
    # Full 4 retries available again, not 0
    w2 = "6666" if code2 != "6666" else "3333"
    st, body = sess.redeem(w2)
    assert st == 401 and body["remainingAttempts"] == 4, (st, body)
    # And redeeming code2 works
    assert sess.redeem(code2) == (200, {"ok": True})

    # 8. Expiry check triggers inside redeem() even if status() was never called
    now[0] = 6000.0
    exp_code, _ = sess.start()
    now[0] = 6120.0
    st, body = sess.redeem(exp_code)
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)
    assert sess.status() == (False, 0)

    # 9. Constant-time compare uses hmac.compare_digest and survives non-ASCII / non-str
    now[0] = 7000.0
    ct_code, _ = sess.start()
    compare_calls = []
    real_compare = A.hmac.compare_digest
    def spy_compare(a, b):
        compare_calls.append((a, b))
        return real_compare(a, b)
    A.hmac.compare_digest = spy_compare
    try:
        st, _ = sess.redeem("café-\ud800")
        assert st == 401, st
        st, _ = sess.redeem(None)
        assert st == 401, st
        st, _ = sess.redeem(ct_code)
        assert st == 200, st
        assert len(compare_calls) == 3, compare_calls
    finally:
        A.hmac.compare_digest = real_compare

    # 10. Concurrency: only ONE thread can redeem a one-shot PIN
    now[0] = 8000.0
    race_code, _ = sess.start()
    barrier = threading.Barrier(12)
    results = []
    res_lock = threading.Lock()
    def racer():
        barrier.wait()
        r = sess.redeem(race_code)
        with res_lock:
            results.append(r)
    threads = [threading.Thread(target=racer) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    statuses = [s for s, _ in results]
    assert statuses.count(200) == 1, statuses
    assert statuses.count(403) == 11, statuses

    # 11. Never log any minted or submitted PIN code
    log_text = open(A.LOG_PATH, "r", encoding="utf-8").read() if os.path.exists(A.LOG_PATH) else ""
    assert "AUDIT PAIR lockout" in log_text, log_text
    for secret_pin in ("0042", code, wrong, code1, w1, code2, w2, exp_code, ct_code, race_code):
        assert secret_pin not in log_text, f"PIN leaked to log: {secret_pin!r}"

    print("test_pairing_session: all ok")
finally:
    shutil.rmtree(tmpdir, ignore_errors=True)
