from demo_auth.session import SESSION_TTL_S, issue_session, is_active


def test_session_lasts_for_the_configured_ttl():
    session = issue_session("alice", now=1000.0)
    assert session.expires_at == 1000.0 + SESSION_TTL_S


def test_token_is_unique_per_session():
    assert issue_session("alice", now=1000.0).token != issue_session("alice", now=1000.0).token


def test_session_is_active_before_expiry():
    session = issue_session("alice", now=1000.0)
    assert is_active(session, now=1000.0)
    assert is_active(session, now=session.expires_at - 1)


def test_session_is_invalid_at_the_expiry_instant():
    # 边界：到达 expires_at 这一刻，会话已经失效
    session = issue_session("alice", now=1000.0)
    assert not is_active(session, now=session.expires_at)


def test_session_is_invalid_after_expiry():
    session = issue_session("alice", now=1000.0)
    assert not is_active(session, now=session.expires_at + 1)
