import logging
import os
import sys
import time
from datetime import time as datetime_time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv

from ai_data_downloader.market_data.market_data_in_memory_info import MarketDataInMemoryInfo
from ai_data_downloader.market_data.market_data_listener import MarketDataListener
from ai_data_downloader.market_data.market_data_repository import MarketDataRepository
from ai_data_downloader.trading_platform.ig_data_downloader_client import IGDataDownloaderClient

logger = logging.getLogger(__name__)

class AiDataDownloader:
    def __init__(
            self,
            ig_data_downloader_client: IGDataDownloaderClient,
            market_data_repository: MarketDataRepository,
            market_data_in_memory_info: MarketDataInMemoryInfo,
            market_data_listener: MarketDataListener,
            epics: list[str]
    ):
        self.ig_data_downloader_client = ig_data_downloader_client
        self.market_data_repository = market_data_repository
        self.market_data_in_memory_info = market_data_in_memory_info
        self.market_data_listener = market_data_listener
        self.epics = epics
        self.ig_consecutive_connection_failures = 0

    def subscribe_to_market_data(self) -> None:
        self.connect()
        # self.ig_data_downloader_client.search_markets("S&P 500")
        self.ig_data_downloader_client.subscribe_to_epics(self.epics, self.market_data_listener)

    def connect(self):
        try:
            self.ig_data_downloader_client.connect()
            logger.info("IG data downloader client connected successfully.")
            self.ig_consecutive_connection_failures = 0

        except Exception as e:
            logger.error(f"Could not connect to IG: {str(e)}")
            self.ig_consecutive_connection_failures += 1
            if self.ig_consecutive_connection_failures > 3:
                logger.error("Failed to connect to IG 3 times in a row. Exiting.")
                os._exit(1)
            return False




def main():
    log_file = Path("./logs/ai_data_downloader.log")
    log_file.parent.mkdir(parents=True, exist_ok=True)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            TimedRotatingFileHandler(
                filename=log_file,
                when="midnight",
                interval=1,
                backupCount=3,
                atTime=datetime_time(hour=0, minute=0),
                encoding="utf-8"
            ),
            logging.StreamHandler(sys.stdout)
        ]
    )



    load_dotenv()
    ig_username = os.environ["LIVE_IG_SERVICE_USERNAME"]
    ig_password = os.environ["LIVE_IG_SERVICE_PASSWORD"]
    ig_api_key = os.environ["LIVE_IG_SERVICE_API_KEY"]
    ig_service_account_type = os.environ["LIVE_IG_SERVICE_ACC_TYPE"]
    ig_service_account_number = os.environ["LIVE_IG_SERVICE_ACC_NUMBER"]
    download_epics = os.environ["DOWNLOAD_EPICS"]
    data_dir = os.getenv("DATA_DIR", "../../data")

    data_dir_path = Path(data_dir).resolve()
    data_dir_path.mkdir(parents=True, exist_ok=True)

    epics = [e.strip() for e in download_epics.split(",") if e.strip()]

    ig_data_downloader_client_bean = IGDataDownloaderClient(ig_username, ig_password, ig_api_key, ig_service_account_type, ig_service_account_number)
    market_data_repository_bean = MarketDataRepository(str(data_dir_path / "ai_market_data.db"))
    market_data_in_memory_info_bean = MarketDataInMemoryInfo()
    market_data_listener_bean = MarketDataListener(market_data_in_memory_info_bean, market_data_repository_bean)

    ai_data_downloader = AiDataDownloader(ig_data_downloader_client_bean, market_data_repository_bean, market_data_in_memory_info_bean, market_data_listener_bean, epics)
    ai_data_downloader.subscribe_to_market_data()

    while True:
        time.sleep(60)

if __name__ == "__main__":
    main()
