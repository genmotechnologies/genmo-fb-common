from django.apps import AppConfig


class SessionRevocationConfig(AppConfig):
    """
    `manage.py consume_session_revocations` (COM-045). Add "genmo_fb_common.session_revocation"
    to INSTALLED_APPS; it has no tables.
    """

    name = "genmo_fb_common.session_revocation"
    label = "gfc_session_revocation"
