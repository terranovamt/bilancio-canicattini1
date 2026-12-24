import unittest
from unittest.mock import Mock, patch

from bot import main as bot_main
from config import Settings


class MainTests(unittest.TestCase):
    def test_polling_retries_bootstrap_network_errors(self) -> None:
        settings = Settings.from_env(
            {
                "BOT_TOKEN": "test-token-placeholder",
                "ALLOWED_USER_IDS": "12345",
                "ADMIN_USER_ID": "12345",
            }
        )
        application = Mock()
        database = Mock()

        with (
            patch.object(bot_main, "load_dotenv"),
            patch.object(bot_main.Settings, "from_env", return_value=settings),
            patch.object(bot_main, "configure_logging"),
            patch.object(bot_main, "Database", return_value=database),
            patch.object(bot_main, "create_application", return_value=application),
        ):
            bot_main.main()

        application.run_polling.assert_called_once_with(
            allowed_updates=["message", "callback_query"],
            bootstrap_retries=-1,
        )
