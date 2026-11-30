from warehouse_service import split_scan_identity, split_needs_refresh


def test_identity_preserves_serial_case_and_punctuation():
    serial = '5\'p0"+kJn%ic+cgEW,HE'
    assert len(serial) == 20
    gtin = '04640638345928'
    canonical = '01'+gtin+'21'+serial
    assert split_scan_identity(canonical) == gtin+serial
    assert split_scan_identity(gtin+serial) == gtin+serial


def test_automatic_refresh_waits_for_introduction_of_own_completed_split_only():
    canonical = '010464063834592821' + 'SERIAL'.ljust(20,'0')
    identity = split_scan_identity(canonical)
    doc = {'splits':[{'state':'done','expected_codes':[{'cis':canonical,'quantity':30}]}],
           'result':{'codes':[{'cis':identity,'status':'EMITTED'}]}}
    assert split_needs_refresh(doc)
    doc['result']['codes'][0]['status'] = 'INTRODUCED'
    doc['result']['codes'][0]['quantity'] = 30
    assert not split_needs_refresh(doc)
    doc['result']['codes'].append({'cis':'other-code','status':'EMITTED'})
    assert not split_needs_refresh(doc)
    doc['result']['codes'][0]['quantity'] = 100
    assert split_needs_refresh(doc)
