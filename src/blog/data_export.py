"""What the blog keeps about an account, for its data export
(``user.services.gdpr``)."""

from blog.models.post import BlogPost
from blog.models.quiz import BlogQuizCompletion
from user.models.account import UserAccount


def reactions_of(user: UserAccount) -> dict[str, list]:
    """The posts *user* liked and the quizzes they were rewarded for."""
    return {
        "liked_blog_posts": list(
            BlogPost.objects.filter(likes=user).values_list("id", flat=True)
        ),
        "blog_quiz_rewards": [
            {
                "post_id": completion.post_id,
                "day": completion.day.isoformat(),
                "points": completion.points,
                "created_at": completion.created_at.isoformat(),
            }
            for completion in BlogQuizCompletion.objects.filter(user=user)
        ],
    }
