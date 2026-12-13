"""Publication notices run independently of the monthly upload schedule."""

import unittest

from campaign.sharing import (
    CONSENT_ACCEPTED,
    CONSENT_TEXT_VERSION,
    LAST_REVIEW,
    NOTICE_SEEN,
    needs_public_notice,
)


class NoticeTests(unittest.TestCase):
    def test_no_donation(self):
        self.assertFalse(needs_public_notice({}, None))

    def test_previous_donors_including_disabled_reminders(self):
        for reminder in (None, 0, 2_000_000_000):
            profile = {
                "donationCampaignReminder": reminder,
                CONSENT_ACCEPTED: "dx-consent-v4",
                "donationCampaignPublicSharing": "dx-consent-v4",
            }
            self.assertTrue(needs_public_notice(profile, "synced-id"))
            profile[NOTICE_SEEN] = CONSENT_TEXT_VERSION
            self.assertFalse(needs_public_notice(profile, "synced-id"))
            self.assertEqual(profile[CONSENT_ACCEPTED], "dx-consent-v4")
            self.assertEqual(profile["donationCampaignReminder"], reminder)

    def test_local_upload_checkpoint_and_current_invitation(self):
        profile = {LAST_REVIEW: 123}
        self.assertTrue(needs_public_notice(profile, None))
        profile[CONSENT_ACCEPTED] = CONSENT_TEXT_VERSION
        self.assertFalse(needs_public_notice(profile, None))
