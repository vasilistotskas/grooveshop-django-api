"""A saved question purges the pages that show the quiz."""

from __future__ import annotations

import pytest

from blog.models.quiz import BlogQuizQuestion
from core.cache.invalidation import surfaces_invalidated_by


@pytest.mark.parametrize(
    "model",
    [BlogQuizQuestion, BlogQuizQuestion._parler_meta.root_model],
    ids=["question", "translation"],
)
def test_a_question_purges_the_blog(model):
    assert "blog" in surfaces_invalidated_by(model)
