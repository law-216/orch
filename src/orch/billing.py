"""Orch's billing-safety semantics: what "subscription_only" actually means.

Orch's billing policy (see `config/global.yaml`'s `billing` section) is:

    subscription_only: true
    allow_paid_fallback: false

In plain language this means: **use only AI usage already included in the
user's existing subscription plan, and never knowingly initiate any
additional monetary charge.** That is a broader guarantee than "don't use
an API key" -- modern AI CLIs (Codex/ChatGPT in particular) can also draw
on purchased/flexible credits, or even automatically purchase more credits
if the user has opted into auto-top-up, entirely through a subscription
session with no API key involved at all. ChatGPT authentication alone is
therefore NOT sufficient proof that a given request stays within the
included allowance.

`BillingCategory` makes this distinction explicit and typed, rather than
leaving "subscription-safe" as an informal notion scattered across
provider adapters. It intentionally stays a small, flat enum -- not a
framework -- because that is all Orch's current billing policy needs.
"""

from __future__ import annotations

from enum import Enum


class BillingCategory(str, Enum):
    """What kind of usage a given AI request is expected to draw from."""

    # Usage already paid for by the user's existing subscription plan.
    # This is the ONLY category Orch may knowingly initiate when
    # `billing.subscription_only` is True and `billing.allow_paid_fallback`
    # is False.
    INCLUDED_SUBSCRIPTION_USAGE = "included_subscription_usage"

    # Usage billed through a separate, metered API key/account.
    PAID_API_USAGE = "paid_api_usage"

    # Usage billed against purchased/flexible credits (e.g. ChatGPT plans
    # that allow buying extra Codex credits beyond the included allowance).
    PAID_CREDIT_USAGE = "paid_credit_usage"

    # Usage that would trigger an automatic credit purchase (e.g. an
    # auto-top-up setting the user enabled on their account).
    AUTOMATIC_CREDIT_PURCHASE = "automatic_credit_purchase"

    # Any other paid provider/billing path not covered above (e.g. a
    # separately billed cloud provider such as Amazon Bedrock).
    OTHER_PAID_PROVIDER_USAGE = "other_paid_provider_usage"


# Every category except the included-subscription one represents a real or
# possible monetary charge. Orch must never knowingly initiate a request
# classified into one of these while `subscription_only` is True and
# `allow_paid_fallback` is False.
PAID_BILLING_CATEGORIES: frozenset[BillingCategory] = frozenset(
    {
        BillingCategory.PAID_API_USAGE,
        BillingCategory.PAID_CREDIT_USAGE,
        BillingCategory.AUTOMATIC_CREDIT_PURCHASE,
        BillingCategory.OTHER_PAID_PROVIDER_USAGE,
    }
)


def is_paid(category: BillingCategory) -> bool:
    """Return True if `category` represents usage that is not fully included
    in the user's existing subscription (i.e. could incur an extra charge).
    """
    return category in PAID_BILLING_CATEGORIES
