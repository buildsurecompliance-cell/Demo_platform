import logging
import sys

from app import create_app
from app.services.notifications.reminder_service import (
    check_and_send_auto_reminders_for_all_users,
)


logger = logging.getLogger(__name__)


def main():
    app = create_app()

    with app.app_context():
        try:
            check_and_send_auto_reminders_for_all_users()
        except Exception:
            logger.exception("COI reminder job failed")
            return 1

    logger.info("COI reminder job finished")
    return 0


if __name__ == "__main__":
    sys.exit(main())
