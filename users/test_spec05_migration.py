"""SPEC-05 lot 1 — migration 0009 : emails existants en minuscules."""

from importlib import import_module

from django.apps import apps
from django.test import TestCase

from users.models import User

migration = import_module("users.migrations.0009_registration_pending")


class LowercaseEmailsTests(TestCase):
    def make(self, number, email):
        user = User.objects.create_user(number, first_name="A", last_name="T")
        # `update` : écrit la casse d'origine, sans passer par `User.save()`.
        User.objects.filter(pk=user.pk).update(email=email)
        return user

    def test_emails_are_lowercased_without_losing_duplicates(self):
        mixed = self.make("+237670000001", "Awa@Example.com")
        taken = self.make("+237670000002", "ali@example.com")
        duplicate = self.make("+237670000003", "Ali@example.com")
        without = self.make("+237670000004", None)

        migration.lowercase_emails(apps, None)

        emails = dict(User.objects.values_list("pk", "email"))
        self.assertEqual(emails[mixed.pk], "awa@example.com")
        self.assertEqual(emails[taken.pk], "ali@example.com")
        self.assertEqual(emails[duplicate.pk], "Ali@example.com")
        self.assertIsNone(emails[without.pk])
