import logging
import os
import sys
from datetime import time as datetime_time
from http.server import HTTPServer, BaseHTTPRequestHandler
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from jinja2 import Environment, FileSystemLoader

from ai_data_downloader.market_data.market_data_repository import MarketDataRepository
from ai_trader.trade.trade_repository import TradeRepository
from ai_web.controllers.market_data.market_data_controller import get_market_data, get_indicators
from ai_web.controllers.graph_controller import display_graph
from ai_web.controllers.index_controller import display_index
from ai_web.controllers.trade_summary.trade_summary import TradeSummaryType
from ai_web.controllers.trade_summary.trade_summary_controller import display_trade_summary
from ai_web.controllers.trade_summary.trade_summary_repository import TradeSummaryRepository
from ai_web.controllers.trades_controller import display_trades, get_trade_by_id, get_trade_by_date_and_epic

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
JINGA2_ENV = Environment(loader=FileSystemLoader(os.path.join(BASE_DIR, "templates")))
CONTEXT_PATH = os.getenv("CONTEXT_PATH", "")
JINGA2_ENV.globals["context_path"] = CONTEXT_PATH

logger = logging.getLogger(__name__)



class AiTraderHTTPServer(HTTPServer):
    def __init__(self, market_data_repository: MarketDataRepository, trade_repository: TradeRepository, trade_summary_repository: TradeSummaryRepository,
                 host: str = "0.0.0.0", port: int = 8080):
        self.market_data_repository = market_data_repository
        self.trade_repository = trade_repository
        self.trade_summary_repository = trade_summary_repository
        super().__init__((host, port), AiTraderHttpRequestHandler)
        logger.info(f"Server is running at http://{host}:{port}")

class AiTraderHttpRequestHandler(BaseHTTPRequestHandler):
    server: AiTraderHTTPServer

    def do_GET(self):
        parsed_url = urlparse(self.path)
        query_params = parse_qs(parsed_url.query)
        match parsed_url.path:
            case path if path.startswith("/static/"):
                self.serve_static_file()
            case "/" | "/index.html":
                model = display_index(self.server.market_data_repository, self.server.trade_repository)
                self.return_view("index.html", model)
            case "/trades":
                opened_at_like = (query_params.get("opened_at_like") or [None])[0]
                model = display_trades(self.server.market_data_repository, self.server.trade_repository, opened_at_like)
                self.return_view("trades.html", model)
            case "/trade_summary":
                summary_type = TradeSummaryType[(query_params.get("type") or ['DAILY'])[0]]
                model = display_trade_summary(self.server.trade_summary_repository, summary_type)
                self.return_view("trade_summary.html", model)
            case "/graph":
                trade_id = (query_params.get("tradeId") or [None])[0]
                trading_day = (query_params.get("tradingDay") or [None])[0]
                epic = (query_params.get("epic") or [None])[0]
                from_param = (query_params.get("from") or [None])[0]
                to_param = (query_params.get("to") or [None])[0]
                freq = (query_params.get("freq") or  [None])[0]
                model = display_graph(self.server.market_data_repository, self.server.trade_repository, trade_id, trading_day, epic, from_param, to_param, freq)
                self.return_view("graph.html", model)

            case "/api/market-data":
                epic = query_params.get("epic")[0]
                from_param = query_params.get("from")[0]
                to_param = query_params.get("to")[0]
                freq = query_params.get("freq")[0]
                data = get_market_data(self.server.market_data_repository, epic, from_param, to_param, freq)
                self.return_js(data)
            case "/api/indicators":
                epic = query_params.get("epic")[0]
                from_param = query_params.get("from")[0]
                to_param = query_params.get("to")[0]
                freq = query_params.get("freq")[0]
                data = get_indicators(self.server.market_data_repository, epic, from_param, to_param, freq)
                self.return_js(data)
            case "/api/trades":
                trade_id = (query_params.get("tradeId") or [None])[0]
                trading_day = (query_params.get("tradingDay") or [None])[0]
                epic = (query_params.get("epic") or [None])[0]
                if trade_id:
                    trade = get_trade_by_id(self.server.trade_repository, trade_id)
                    if trade:
                        self.return_js(trade)
                    else:
                        self.send_error(404, "Trade Not Found")
                elif trading_day:
                    trades = get_trade_by_date_and_epic(self.server.trade_repository, trading_day, epic)
                    self.return_js(trades)

            case _:
                self.send_error(404, "Asset Not Found")

    def serve_static_file(self):
        relative_path = self.path.lstrip("/")
        file_path = os.path.join(BASE_DIR, relative_path)

        if not os.path.abspath(file_path).startswith(BASE_DIR):
            self.send_error(403, "Access Denied")
            return

        if os.path.exists(file_path) and os.path.isfile(file_path):
            self.send_response(200)

            if file_path.endswith(".css"):
                self.send_header("Content-Type", "text/css")
            elif file_path.endswith(".js"):
                self.send_header("Content-Type", "application/javascript")

            self.end_headers()

            with open(file_path, "rb") as f:
                self.wfile.write(f.read())
        else:
            self.send_error(404, "Asset Not Found")

    def return_view(self, template: str, model):
        src = JINGA2_ENV.get_template(template)
        final_html = src.render(**model)

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(final_html.encode('utf-8'))

    def return_js(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data.encode('utf-8'))



def main():
    log_file = Path("./logs/ai_web.log")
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



    data_dir = Path(os.getenv("DATA_DIR", "../../data")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    market_data_repository_bean = MarketDataRepository(str(data_dir / "ai_market_data.db"))
    trade_repository_bean = TradeRepository(str(data_dir / "ai_trades.db"))
    trade_summary_repository_bean = TradeSummaryRepository(str(data_dir / "ai_trades.db"))
    ai_trader_http_server = AiTraderHTTPServer(market_data_repository_bean, trade_repository_bean, trade_summary_repository_bean)
    ai_trader_http_server.serve_forever()

if __name__ == "__main__":
    main()
