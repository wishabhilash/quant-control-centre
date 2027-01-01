"""FastAPI dependency injection for service singletons."""
from __future__ import annotations

from functools import lru_cache

from app.core.config import Settings, get_settings
from app.services.broker_scheduler import BrokerScheduler
from app.services.broker_service import BrokerService
from app.services.code_service import CodeService
from app.services.container_service import ContainerService
from app.services.deploy_service import DeployService
from app.services.log_service import LogService
from app.services.process_service import ProcessService
from app.services.scheduler_service import SchedulerService
from app.services.strategy_service import StrategyService
from app.services.tick_service import TickService
from app.services.user_service import UserService
from app.storage.broker_store import BrokerStore
from app.storage.secret_store import SecretStore
from app.storage.s3 import S3Storage
from app.storage.strategy_store import StrategyStore
from app.storage.user_store import UserStore


@lru_cache
def get_storage() -> S3Storage:
    return S3Storage(get_settings())


@lru_cache
def get_user_store() -> UserStore:
    return UserStore(get_storage())


@lru_cache
def get_user_service() -> UserService:
    return UserService(get_settings(), get_user_store())


@lru_cache
def get_broker_scheduler() -> BrokerScheduler:
    return BrokerScheduler(get_settings())


@lru_cache
def get_broker_store() -> BrokerStore:
    return BrokerStore(get_storage())


@lru_cache
def get_secret_store() -> SecretStore:
    return SecretStore(get_settings())


@lru_cache
def get_broker_service() -> BrokerService:
    return BrokerService(get_settings(), get_broker_store(),
                         get_secret_store(), get_broker_scheduler())


@lru_cache
def get_paper_broker_service():
    from app.services.paper_broker_service import PaperBrokerService

    return PaperBrokerService(get_settings(), tick_service=get_tick_service())


@lru_cache
def get_dfa_reconcile_service():
    from app.services.dfa_reconcile_service import DfaReconcileService

    return DfaReconcileService(get_settings(), get_strategy_service(),
                               get_broker_service())


@lru_cache
def get_symbol_master_service():
    from app.services.symbol_master_service import SymbolMasterService

    return SymbolMasterService(get_settings())


@lru_cache
def get_copy_service() -> "CopyService":
    from app.services.copy_service import CopyService

    return CopyService(get_settings(), get_strategy_service(),
                       get_user_service())


@lru_cache
def get_tick_service() -> TickService:
    return TickService(get_settings(), get_broker_store(),
                       get_broker_service())


@lru_cache
def get_store() -> StrategyStore:
    return StrategyStore(get_storage())


@lru_cache
def get_strategy_service() -> StrategyService:
    return StrategyService(get_store(), CodeService(get_store()), get_settings())


@lru_cache
def get_code_service() -> CodeService:
    return CodeService(get_store(), get_settings())


@lru_cache
def get_deploy_service() -> DeployService:
    return DeployService(get_settings(), get_strategy_service(),
                         process_service=get_process_service())


@lru_cache
def get_scheduler_service() -> SchedulerService:
    return SchedulerService(get_settings(), get_strategy_service())


@lru_cache
def get_process_service() -> ProcessService:
    return ProcessService(get_settings(), get_strategy_service(),
                          get_broker_service(), get_tick_service(),
                          get_container_service(), get_user_service())


@lru_cache
def get_container_service() -> ContainerService:
    return ContainerService()


@lru_cache
def get_log_service() -> LogService:
    return LogService(get_settings(), get_process_service())
