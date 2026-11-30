"""Organization validation for the embedded GIS division engine."""
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


@dataclass
class Settings:
    data: Path
    mode: str
    user: str
    password: str
    organizations: list[dict]
    root: Path | None = None
    file_signing_enabled: bool = False
    signer_token: str = ''
    signer_thumbprint: str = ''
    internal_token: str = ''

    @staticmethod
    def validate_organizations(orgs):
        required={'inn','name','true_api_url','oms_url','oms_id','oms_connection','template_id'}
        if not isinstance(orgs,list) or any(not isinstance(o,dict) or not required.issubset(o) or
            any(not isinstance(o[key],str) for key in required-{'template_id'}) for o in orgs):
            raise ValueError('Укажите все поля организаций СУЗ')
        if not isinstance(orgs, list) or len(orgs) > 30 or len({o['inn'] for o in orgs}) != len(orgs):
            raise ValueError('Укажите до 30 организаций без повторов ИНН')
        for o in orgs:
            if not isinstance(o['inn'], str) or not o['inn'].isascii() or not o['inn'].isdigit() or len(o['inn']) not in (10, 12):
                raise ValueError('ИНН должен содержать 10 или 12 цифр')
            if not isinstance(o['name'], str) or not o['name'].strip() or len(o['name']) > 120:
                raise ValueError('Заполните наименование организации')
            for name in ('true_api_url', 'oms_url'):
                parsed = urlparse(o[name])
                if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
                    raise ValueError(f'{name}: укажите базовый HTTPS-адрес без пути')
                o[name] = o[name].rstrip('/')
            from uuid import UUID
            for field in ('oms_id', 'oms_connection'):
                try:
                    value = UUID(o[field])
                    if value.int == 0:
                        raise ValueError()
                    o[field] = str(value)
                except (ValueError, TypeError, AttributeError):
                    raise ValueError(f'{o["name"]}: заполните действительный {field} из ЛК СУЗ')
            if o['template_id'] not in (36, 37):
                raise ValueError('Поддерживаются шаблоны радиоэлектроники 36 и 37')

