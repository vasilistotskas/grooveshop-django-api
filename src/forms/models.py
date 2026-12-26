"""What visitors answered to the forms a store made in the page builder.

The form itself, its fields, rules and texts, lives in the page's document
(``builder.forms``). An answer is kept so that it reads the same whatever
happens to the page: each field with the label the visitor saw, a choice with
the words of the option, and the text that told them what the answers are for.
"""

from __future__ import annotations

from django.contrib.postgres.indexes import BTreeIndex, GinIndex
from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from tenant.staff_actors import StaffActor


class FormAnswerQuerySet(models.QuerySet["FormAnswer"]):
    def waiting(self):
        """What someone of the store has still to look at."""
        return self.filter(handled_at__isnull=True, suspected_spam=False)

    def waiting_counts(self) -> dict[str, int]:
        """What waits, and the suspected spam nobody has looked at, which is
        deleted unread (``forms.tasks.purge_expired_form_answers``): apart, in
        one query."""
        return self.filter(handled_at__isnull=True).aggregate(
            form_answers_waiting=models.Count(
                "pk", filter=models.Q(suspected_spam=False)
            ),
            suspected_spam_waiting=models.Count(
                "pk", filter=models.Q(suspected_spam=True)
            ),
        )


class FormAnswer(models.Model):
    """One sent form. Written only by ``forms.answering.take``; the store's
    team marks it as handled in the admin and changes nothing else.

    It holds no IP address and no browser: what limits abuse counts visitors
    in Redis, for a minute (``forms.throttles``).
    """

    #: Minted by the page when the form is opened, so a form sent twice is
    #: kept once.
    answer_id = models.UUIDField(_("Answer id"), unique=True, editable=False)
    document_key = models.CharField(_("Page"), max_length=80)
    version_number = models.PositiveIntegerField(
        _("Page version"),
        help_text=_("The published version of the page the form was on."),
    )
    form_id = models.CharField(_("Form id"), max_length=64)
    form_name = models.TextField(_("Form"))
    purpose = models.TextField(
        _("Purpose"),
        help_text=_("What the visitor was told the answers are for."),
    )
    locale = models.CharField(_("Language"), max_length=10)
    path = models.CharField(
        _("Address"),
        max_length=500,
        help_text=_("Where the visitor was, as their browser said."),
    )
    answers = models.JSONField(
        _("Answers"),
        help_text=_("[{id, type, label, value}], in the order of the form"),
    )
    search_text = models.TextField(
        _("Search text"),
        default="",
        db_default="",
        editable=False,
        help_text=_(
            "The form, the address, the email and the answers, without case "
            "or accents: what the list's search reads."
        ),
    )
    email = models.EmailField(
        _("Email"),
        blank=True,
        default="",
        db_default="",
        help_text=_("What the form's first email field holds."),
    )
    user = models.ForeignKey(
        "user.UserAccount",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="form_answers",
        verbose_name=_("Customer"),
        help_text=_("The account the visitor was signed in to, if any."),
    )
    suspected_spam = models.BooleanField(
        _("Suspected spam"), default=False, db_default=False
    )
    emailed = models.BooleanField(
        _("Emailed"),
        default=False,
        db_default=False,
        help_text=_(
            "An email about it was asked for: none is for suspected spam, nor "
            "past the hourly limit."
        ),
    )
    handled_at = models.DateTimeField(_("Handled at"), null=True, blank=True)
    handled_by_staff_id = models.BigIntegerField(
        _("Handled by (staff)"), null=True, blank=True
    )
    handled_by_staff = StaffActor()
    created_at = models.DateTimeField(_("Sent at"), auto_now_add=True)

    objects = FormAnswerQuerySet.as_manager()

    class Meta(TypedModelMeta):
        verbose_name = _("Form answer")
        verbose_name_plural = _("Form answers")
        ordering = ["-created_at", "-id"]
        indexes = [
            BTreeIndex(fields=["created_at"], name="form_answer_created_ix"),
            BTreeIndex(fields=["email"], name="form_answer_email_ix"),
            # The search is ``LIKE '%word%'`` over up to 50,000 answers.
            GinIndex(
                fields=["search_text"],
                name="form_answer_search_ix",
                opclasses=["gin_trgm_ops"],
            ),
            models.Index(
                fields=["document_key", "form_id", "created_at"],
                name="form_answer_form_ix",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.form_name} #{self.pk}"


class NoticeLevel(models.TextChoices):
    NEARLY_FULL = "nearly_full", _("Nearly full")
    FULL = "full", _("Full")


class FormAnswersNotice(models.Model):
    """What the store's team was told of its place for answers, one row a
    level. Written only by ``forms.answering``, under its lock."""

    level = models.CharField(
        _("Level"), max_length=16, choices=NoticeLevel.choices, unique=True
    )
    due = models.BooleanField(
        _("Due"),
        default=True,
        db_default=True,
        help_text=_("The mark was passed and the team is not told yet."),
    )
    told_at = models.DateTimeField(_("Told at"), null=True, blank=True)

    class Meta(TypedModelMeta):
        verbose_name = _("Notice of the place for form answers")
        verbose_name_plural = _("Notices of the place for form answers")

    def __str__(self) -> str:
        return self.level
