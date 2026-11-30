from uuid import uuid4

def organization():
    return dict(inn='7700000000',name='Пилотная организация',oms_id=str(uuid4()),
                oms_connection=str(uuid4()),template_id=36,true_api_url='https://markirovka.crpt.ru',oms_url='https://suzgrid.crpt.ru')
