# Fails on purpose, to show that GitHub blocks it. The next commit removes this file.
def test_a_failing_test_blocks_the_merge():
    assert False  # noqa: B011
