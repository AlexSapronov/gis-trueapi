"""Unavailable verification is retryable and never evidence of defective goods."""
from models import ErrorCategory

PRODUCT_ERRORS = {ErrorCategory.DM_STRUCTURE, ErrorCategory.GTIN_CHECKSUM,
                  ErrorCategory.KM_NOT_FOUND}


def pending(result):
    return (result is None or bool(result.error_category and result.error_category not in PRODUCT_ERRORS)
            or (not result.api_checked and not result.error_category))


def unavailable():
    from warehouse_store import WarehouseError
    return WarehouseError('Проверка ЧЗ временно недоступна. Скан остался в очереди. '
                          'Дождитесь восстановления связи и повторите отправку; '
                          'ошибка товара не установлена.',503,code='scan_verification_unavailable')
