"""PairingSession, normalize_pair_ip, and compute_pairing_proof unit tests with a fake monotonic clock."""
import os, re, shutil, sys, tempfile, threading
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import agent as A

tmpdir = tempfile.mkdtemp(prefix="pulse_pair_sess_")
old_log_path = A.LOG_PATH
A.LOG_PATH = os.path.join(tmpdir, "test.log")

HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
CANON_NONCE = "0123456789abcdef0123456789abcdef"
CANON_PROOF = "5370e76677509f3df70396271b01189999a9fee18c0e10dd6ea07748a04115b0"
OTHER_NONCE = "fedcba9876543210fedcba9876543210"
BAD_PROOF = "0" * 64


def proof_for(pin, ip="127.0.0.1", port=8770, nonce=CANON_NONCE):
    return A.compute_pairing_proof(pin, ip, port, nonce)


try:
    # 0. IP normalization and canonical PBKDF2-HMAC-SHA256 vector
    assert A.normalize_pair_ip("::ffff:192.168.1.50") == "192.168.1.50"
    assert A.normalize_pair_ip("::FFFF:192.168.1.50") == "192.168.1.50"
    assert A.normalize_pair_ip("FE80::1%eth0") == "fe80::1"
    assert A.normalize_pair_ip("[::1]") == "::1"
    assert A.normalize_pair_ip("[FE80::1%en0]") == "fe80::1"
    assert A.normalize_pair_ip("") == ""
    assert A.normalize_pair_ip(None) == ""

    assert A.compute_pairing_proof("0482", "192.168.1.50", 8770, CANON_NONCE) == CANON_PROOF
    assert A.compute_pairing_proof("0482", "::ffff:192.168.1.50", 8770, CANON_NONCE) == CANON_PROOF
    assert A.compute_pairing_proof("0482", "192.168.1.99", 8770, CANON_NONCE) != CANON_PROOF
    assert A.compute_pairing_proof("0482", "192.168.1.50", 8771, CANON_NONCE) != CANON_PROOF
    assert A.compute_pairing_proof("0482", "192.168.1.50", 8770, OTHER_NONCE) != CANON_PROOF

    now = [1000.0]
    clock = lambda: now[0]
    sess = A.PairingSession(clock=clock)

    # 1. Idle state before start()
    assert sess.status() == (False, 0, None)
    st, body = sess.verify_proof(BAD_PROOF, CANON_NONCE, "127.0.0.1", 8770)
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)
    # Bad proof/nonce/ip/port format rejected with 400 before inactive check
    for bad_args in (
        ("not-hex", CANON_NONCE, "127.0.0.1", 8770),
        ("A" * 64, CANON_NONCE, "127.0.0.1", 8770),
        (BAD_PROOF, "short", "127.0.0.1", 8770),
        (BAD_PROOF, CANON_NONCE.upper(), "127.0.0.1", 8770),
        (BAD_PROOF, CANON_NONCE, "", 8770),
        (BAD_PROOF, CANON_NONCE, "127.0.0.1", 0),
        (BAD_PROOF, CANON_NONCE, "127.0.0.1", True),
        (None, CANON_NONCE, "127.0.0.1", 8770),
        ("café-\ud800", CANON_NONCE, "127.0.0.1", 8770),
    ):
        st, body = sess.verify_proof(*bad_args)
        assert st == 400 and body == {"ok": False, "error": "invalid pairing proof format"}, (bad_args, st, body)

    # 2. start() mints zero-padded 4-digit PIN from secrets.randbelow(10000) and 32-hex pairNonce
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
        active0, exp0, nonce0 = sess.status()
        assert active0 is True and exp0 == 120 and HEX32_RE.fullmatch(nonce0 or ""), (active0, exp0, nonce0)
    finally:
        A.secrets.randbelow = real_randbelow

    # Random sampling produces 4 ASCII digits and unique 32-hex nonces across many calls
    sample_sess = A.PairingSession(clock=clock)
    codes = []
    nonces = []
    for _ in range(100):
        c, t = sample_sess.start()
        assert t == 120
        codes.append(c)
        _, _, n = sample_sess.status()
        assert HEX32_RE.fullmatch(n or "")
        nonces.append(n)
    assert all(isinstance(c, str) and re.fullmatch(r"[0-9]{4}", c) for c in codes)
    assert len(set(codes)) > 60  # CSPRNG, not constant
    assert len(set(nonces)) == 100  # fresh 16-byte nonce on every start()

    # 3. status() countdown in 1..120 else 0, ceiling semantics, exact expiry boundary clears nonce
    assert sess.status() == (True, 120, nonce0)
    now[0] = 1000.001
    assert sess.status() == (True, 120, nonce0)
    now[0] = 1001.0
    assert sess.status() == (True, 119, nonce0)
    now[0] = 1060.2
    assert sess.status() == (True, 60, nonce0)
    now[0] = 1119.001
    assert sess.status() == (True, 1, nonce0)
    now[0] = 1119.999
    assert sess.status() == (True, 1, nonce0)
    # Exact boundary now == expiresAt -> inactive, clears PIN and pairNonce
    now[0] = 1120.0
    assert sess.status() == (False, 0, None)
    st, body = sess.verify_proof(proof_for("0042", "127.0.0.1", 8770, nonce0), nonce0, "127.0.0.1", 8770)
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)

    # 4. Canonical vector verify_proof (with ::ffff: normalization), stale nonce 403, one-shot consume
    now[0] = 2000.0
    canon_sess = A.PairingSession(
        clock=clock,
        pin_generator=lambda: "0482",
        nonce_generator=lambda: CANON_NONCE,
    )
    c_pin, c_ttl = canon_sess.start()
    assert c_pin == "0482" and c_ttl == 120
    assert canon_sess.status() == (True, 120, CANON_NONCE)

    # Stale/wrong nonce -> 403 pairing session changed (burns no attempt)
    st, body = canon_sess.verify_proof(CANON_PROOF, OTHER_NONCE, "192.168.1.50", 8770)
    assert st == 403 and body == {"ok": False, "error": "pairing session changed"}, (st, body)
    assert canon_sess.status() == (True, 120, CANON_NONCE)

    # Match with ::ffff: IPv4-mapped local IP succeeds and consumes PIN + nonce
    st, body = canon_sess.verify_proof(CANON_PROOF, CANON_NONCE, "::ffff:192.168.1.50", 8770)
    assert st == 200 and body == {"ok": True}, (st, body)
    assert canon_sess.status() == (False, 0, None)
    # Immediate replay fails with 403
    st, body = canon_sess.verify_proof(CANON_PROOF, CANON_NONCE, "192.168.1.50", 8770)
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)

    # 5. Wrong proofs 1..4 (including forwarded proof for wrong IP) -> 401 remainingAttempts 4..1;
    #    bad format and stale nonce do NOT burn attempts; 5th right proof still succeeds
    now[0] = 3000.0
    code, _ = sess.start()
    _, _, nonce5 = sess.status()
    good5 = proof_for(code, "127.0.0.1", 8770, nonce5)
    forwarded5 = proof_for(code, "192.168.1.99", 8770, nonce5)
    for idx, expected_rem in enumerate((4, 3, 2, 1), start=1):
        st_f, body_f = sess.verify_proof("xyz", nonce5, "127.0.0.1", 8770)
        assert st_f == 400 and body_f == {"ok": False, "error": "invalid pairing proof format"}
        st_n, body_n = sess.verify_proof(good5, OTHER_NONCE, "127.0.0.1", 8770)
        assert st_n == 403 and body_n == {"ok": False, "error": "pairing session changed"}
        wrong_proof = forwarded5 if idx == 1 else BAD_PROOF
        st, body = sess.verify_proof(wrong_proof, nonce5, "127.0.0.1", 8770)
        assert st == 401 and body == {
            "ok": False,
            "error": "invalid pairing code",
            "remainingAttempts": expected_rem,
        }, (expected_rem, st, body)
        assert sess.status()[0] is True
    # 5th attempt with the right host-bound proof still succeeds and consumes
    st, body = sess.verify_proof(good5, nonce5, "127.0.0.1", 8770)
    assert st == 200 and body == {"ok": True}, (st, body)
    assert sess.status() == (False, 0, None)

    # 6. 5th wrong attempt -> clear PIN + nonce + 60 s cooldown + 429; check order during & after cooldown
    now[0] = 4000.0
    code_lock, _ = sess.start()
    _, _, nonce6 = sess.status()
    good6 = proof_for(code_lock, "127.0.0.1", 8770, nonce6)
    for expected_rem in (4, 3, 2, 1):
        st, body = sess.verify_proof(BAD_PROOF, nonce6, "127.0.0.1", 8770, client_ip="192.168.1.55")
        assert st == 401 and body["remainingAttempts"] == expected_rem, (st, body)

    # 5th wrong triggers lockout at t=4010.0
    now[0] = 4010.0
    st, body = sess.verify_proof(BAD_PROOF, nonce6, "127.0.0.1", 8770, client_ip="192.168.1.55")
    assert st == 429 and body == {
        "ok": False,
        "error": "too many attempts",
        "retryAfter": 60,
    }, (st, body)
    # PIN and nonce cleared and status inactive during cooldown
    assert sess.status() == (False, 0, None)

    # During cooldown: bad format still returns 400; valid shape returns 429 BEFORE "pairing not active"
    assert sess.verify_proof("bad", nonce6, "127.0.0.1", 8770) == (
        400, {"ok": False, "error": "invalid pairing proof format"}
    )
    now[0] = 4010.1
    st, body = sess.verify_proof(good6, nonce6, "127.0.0.1", 8770)
    assert st == 429 and body == {
        "ok": False,
        "error": "too many attempts",
        "retryAfter": 60,
    }, (st, body)

    now[0] = 4040.5  # 29.5 s remaining -> ceil = 30
    st, body = sess.verify_proof(BAD_PROOF, nonce6, "127.0.0.1", 8770)
    assert st == 429 and body == {
        "ok": False,
        "error": "too many attempts",
        "retryAfter": 30,
    }, (st, body)

    now[0] = 4069.9  # 0.1 s remaining -> ceil = 1
    st, body = sess.verify_proof(BAD_PROOF, nonce6, "127.0.0.1", 8770)
    assert st == 429 and body == {
        "ok": False,
        "error": "too many attempts",
        "retryAfter": 1,
    }, (st, body)

    # At exact cooldown end (4010 + 60 = 4070.0): cooldown is over, PIN was cleared -> 403
    now[0] = 4070.0
    st, body = sess.verify_proof(good6, nonce6, "127.0.0.1", 8770)
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)

    # 7. start() during cooldown or after partial failures resets failures, rotates nonce, clears cooldown
    now[0] = 5000.0
    code1, _ = sess.start()
    _, _, n1 = sess.status()
    for _ in range(5):
        sess.verify_proof(BAD_PROOF, n1, "127.0.0.1", 8770)
    assert sess.verify_proof(BAD_PROOF, n1, "127.0.0.1", 8770)[0] == 429
    now[0] = 5005.0
    code2, ttl2 = sess.start()
    active2, exp2, n2 = sess.status()
    assert ttl2 == 120 and active2 is True and exp2 == 120 and n2 != n1
    # Old nonce gets 403 pairing session changed (burns 0 attempts)
    assert sess.verify_proof(proof_for(code1, "127.0.0.1", 8770, n1), n1, "127.0.0.1", 8770) == (
        403, {"ok": False, "error": "pairing session changed"}
    )
    # Full 4 retries available again, not 0
    st, body = sess.verify_proof(BAD_PROOF, n2, "127.0.0.1", 8770)
    assert st == 401 and body["remainingAttempts"] == 4, (st, body)
    # And verifying code2 with n2 works
    good2 = proof_for(code2, "127.0.0.1", 8770, n2)
    assert sess.verify_proof(good2, n2, "127.0.0.1", 8770) == (200, {"ok": True})

    # 8. Expiry check triggers inside verify_proof() even if status() was never called
    now[0] = 6000.0
    exp_sess = A.PairingSession(clock=clock, pin_generator=lambda: "1357", nonce_generator=lambda: CANON_NONCE)
    exp_code, _ = exp_sess.start()
    now[0] = 6120.0
    st, body = exp_sess.verify_proof(proof_for(exp_code, "127.0.0.1", 8770, CANON_NONCE), CANON_NONCE, "127.0.0.1", 8770)
    assert st == 403 and body == {"ok": False, "error": "pairing not active"}, (st, body)
    assert exp_sess.status() == (False, 0, None)

    # 9. Constant-time compare uses hmac.compare_digest on ASCII bytes for both nonce (32B) and proof (64B)
    now[0] = 7000.0
    ct_code, _ = sess.start()
    _, _, ct_nonce = sess.status()
    ct_proof = proof_for(ct_code, "127.0.0.1", 8770, ct_nonce)
    compare_calls = []
    real_compare = A.hmac.compare_digest
    def spy_compare(a, b):
        compare_calls.append((type(a), type(b), len(a), len(b)))
        return real_compare(a, b)
    A.hmac.compare_digest = spy_compare
    try:
        st, _ = sess.verify_proof(BAD_PROOF, ct_nonce, "127.0.0.1", 8770)
        assert st == 401, st
        st, _ = sess.verify_proof(ct_proof, ct_nonce, "127.0.0.1", 8770)
        assert st == 200, st
        assert (bytes, bytes, 32, 32) in compare_calls, compare_calls
        assert (bytes, bytes, 64, 64) in compare_calls, compare_calls
    finally:
        A.hmac.compare_digest = real_compare

    # 10. Concurrency: only ONE thread can consume a one-shot PIN proof
    now[0] = 8000.0
    race_code, _ = sess.start()
    _, _, race_nonce = sess.status()
    race_proof = proof_for(race_code, "127.0.0.1", 8770, race_nonce)
    barrier = threading.Barrier(12)
    results = []
    res_lock = threading.Lock()
    def racer():
        barrier.wait()
        r = sess.verify_proof(race_proof, race_nonce, "127.0.0.1", 8770)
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

    # 11. Never log any minted PIN or submitted proof
    log_text = open(A.LOG_PATH, "r", encoding="utf-8").read() if os.path.exists(A.LOG_PATH) else ""
    assert "AUDIT PAIR lockout" in log_text, log_text
    for secret in ("0042", "0482", code, code_lock, code1, code2, exp_code, ct_code, race_code,
                   CANON_PROOF, good5, good6, good2, ct_proof, race_proof):
        assert secret not in log_text, f"secret leaked to log: {secret!r}"

    print("test_pairing_session: all ok")
finally:
    A.LOG_PATH = old_log_path
    shutil.rmtree(tmpdir, ignore_errors=True)
