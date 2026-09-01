from orch.billing import BillingCategory, PAID_BILLING_CATEGORIES, is_paid


def test_included_subscription_usage_is_not_paid():
    assert is_paid(BillingCategory.INCLUDED_SUBSCRIPTION_USAGE) is False


def test_all_other_categories_are_paid():
    for category in BillingCategory:
        if category is BillingCategory.INCLUDED_SUBSCRIPTION_USAGE:
            continue
        assert is_paid(category) is True
        assert category in PAID_BILLING_CATEGORIES


def test_paid_categories_set_excludes_included_usage():
    assert BillingCategory.INCLUDED_SUBSCRIPTION_USAGE not in PAID_BILLING_CATEGORIES
