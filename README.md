# aitrade
An application that uses AI to run tradings for you!

You can view the application live at [https://nio-matrix.uk/aitrade/](https://nio-matrix.uk/aitrade/).



## Architecture


```mermaid
flowchart LR

    User(("User"))
    
    subgraph System
        
    
        subgraph Apps
            subgraph ai_data_downloader
                AiDataDownloader
                MarketDataListener
            end
            
            subgraph ai_trader [ai_trader]
                Trader
                OpenAIEngine
            end
            
            subgraph ai_web [ai_web]
                AiTraderHTTPServer
            end
        end
        
        ai_market_data_db[(ai_market_data_db)]
        ai_trades_db[(ai_trades_db)]
        GPU[RTX 3090]
    end

    IG[IG API]

    %% Flow Rules
    User -->|Http| AiTraderHTTPServer
    AiTraderHTTPServer -->|Read| ai_market_data_db
    AiTraderHTTPServer -->|Read| ai_trades_db

    AiDataDownloader -->|Subscribe| IG 
    IG -->|Sends Market Data| MarketDataListener
    MarketDataListener -->|Save| ai_market_data_db

    Trader -->|Read| ai_market_data_db
    Trader -->|Ask for recommendation| OpenAIEngine
    OpenAIEngine -->|Ask| GPU
    Trader -->|Make a trade| IG
    Trader -->|Save| ai_trades_db
    
    style Apps stroke-width:0, color:transparent
    style ai_data_downloader fill:#777777
    style ai_trader fill:#777777
    style ai_web fill:#777777
```



### ai_data_downloader

This module is responsible for downloading and storing market data from the IG API.

### ai_trader

This module is responsible for executing trades based on the downloaded market data and the trading strategy implemented in the `trading_engine` module.

### ai_web

This module is responsible for providing a web interface to view the trading results and market data.


## Development

Install system packages:

    sudo apt update
    sudo apt install python3 python3-pip python3-venv python-is-python3 pipx

Install the requirements:

    python -m venv .venv
    source .venv/bin/activate
    pip install .

Setup IG and Gemini API keys as described in https://www.ig.com/uk/myig/settings/api-keys

In the root folder, create a `.env` file and add all your configuration.



## Run

To execute the application from the project root with correct module resolution paths

### ai_data_downloader

    PYTHONPATH=src python src/ai_data_downloader/app.py

Configuration is read from environment variables (the downloader loads a root `.env` file). Variables marked **required** must be set; all others are optional and use the listed default when omitted.

#### Configuration

| Variable | Required? | Default / description |
|---|---|---|
| `DATA_DIR` | No | `../../data` (resolved relative to the working directory); stores `ai_market_data.db`. |
| `LIVE_IG_SERVICE_API_KEY` | Yes | IG API key for the live account. |
| `LIVE_IG_SERVICE_USERNAME` | Yes | IG username. |
| `LIVE_IG_SERVICE_PASSWORD` | Yes | IG password. |
| `LIVE_IG_SERVICE_ACC_TYPE` | Yes | IG account type value. |
| `LIVE_IG_SERVICE_ACC_NUMBER` | Yes | IG account number. |
| `DOWNLOAD_EPICS` | Yes | Comma-separated market epic codes, e.g. `IX.D.FTSE.DAILY.IP,IX.D.SPTRD.DAILY.IP`. |

### ai_trader

    PYTHONPATH=src python src/ai_trader/app.py

Configuration is read from environment variables (the trader loads a root `.env` file). Variables marked **required** must be set; all others are optional and use the listed default when omitted.

#### Configuration

| Variable | Required? | Default / description |
|---|---|---|
| `DATA_DIR` | No | `../../data` (resolved relative to the working directory); stores the market-data and trades databases. |
| `IG_ACCOUNT_TYPE` | Yes | Selects which IG credentials are used: `LIVE` or `DEMO`. |
| `<LIVE or DEMO>_IG_SERVICE_API_KEY` | Yes, for selected account | API key for the account selected by `IG_ACCOUNT_TYPE`. |
| `<LIVE or DEMO>_IG_SERVICE_USERNAME` | Yes, for selected account | Username for the selected account. |
| `<LIVE or DEMO>_IG_SERVICE_PASSWORD` | Yes, for selected account | Password for the selected account. |
| `<LIVE or DEMO>_IG_SERVICE_ACC_TYPE` | Yes, for selected account | IG account type value for the selected account. |
| `<LIVE or DEMO>_IG_SERVICE_ACC_NUMBER` | Yes, for selected account | Account number for the selected account. |
| `OPEN_STRATEGY` | Yes | `EmaMomentumPullbackOpenStrategy` or `AiOpenStrategy`. |
| `CLOSE_STRATEGY` | Yes | `EmaMomentumPullbackCloseStrategy` or `AiCloseStrategy`. |
| `TRADING_EPICS` | Yes | Comma-separated epic codes, e.g. `IX.D.FTSE.DAILY.IP,IX.D.SPTRD.DAILY.IP`. |
| `OPENAI_BASE_URL` | Only for an AI strategy | Base URL of the OpenAI-compatible API. |
| `OPENAI_MODEL` | Only for an AI strategy | Model name. |
| `OPENAI_API_KEY` | No | Unset; provide it if the API requires a key. |
| `OPENAI_NUM_CTX` | No | `2048`. |
| `OPENAI_TEMPERATURE` | No | `0.1`. |
| `OPENAI_TIMEOUT` | No | `240` seconds. |
| `LEVERAGE` | No | `1.0`. |
| `EVALUATE_ENTER_THE_MARKET_INTERVAL_IN_MINUTES` | No | `1`. |
| `EVALUATE_EXIT_THE_MARKET_INTERVAL_IN_MINUTES` | No | `1`. |
| `TRADE_MINIMUM_LENGTH_IN_MINUTES` | No | `4`. |

Only the IG credential variables matching the selected account are needed (for example, `DEMO_IG_SERVICE_USERNAME` when `IG_ACCOUNT_TYPE=DEMO`). OpenAI settings are needed when either the open or close strategy is an AI strategy; `OPENAI_API_KEY` is optional.

### ai_web

    PYTHONPATH=src python src/ai_web/app.py

Configuration is read from environment variables. Variables marked **required** must be set; all others are optional and use the listed default when omitted.

#### Configuration

| Variable | Required? | Default / description |
|---|---|---|
| `DATA_DIR` | No | `../../data` (resolved relative to the working directory); in the deployment it may be set to `/app/data`. |
| `CONTEXT_PATH` | No | Empty string; set to `/aitrade` when serving the application under that URL prefix. |



## Useful commands

### Command to test AI

    time curl http://server:9402/api/chat -H "Content-Type: application/json"   -d '{"model": "qwen2.5-coder:32b", "stream": false, "options": {"num_ctx": 16384}, "messages": [{"role": "user", "content": "Hello, how much is 4 * 5?"}]}'

### Query SQLite in prod

market data

    docker exec -it ai_data_downloader python3 -c "import sqlite3; print(sqlite3.connect('/app/data/ai_market_data.db').execute('SELECT * FROM MARKET_DATA ORDER BY DATE TIME DESC LIMIT 10;').fetchall())"

trades

    docker exec -it ai_data_downloader python3 -c "import sqlite3; print(sqlite3.connect('/app/data/ai_trades.db').execute('SELECT * FROM TRADES;').fetchall())"

### Copy Data Locally

    scp server:/home/nio/docker-stack/aitrade/data/* ./data/
