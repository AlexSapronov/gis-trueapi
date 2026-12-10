"""Generate an operator-specific HTTP exception for one private LAN server.

The generated source-set overlay is ignored by Git. Build officeLan with the
same origin as -PwarehouseOfficeHttpOrigin; office remains HTTPS-only.
"""
import argparse
import ipaddress
from pathlib import Path
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET


def generate(origin, output):
    value=urlsplit(origin)
    ip=ipaddress.IPv4Address(value.hostname or '')
    allowed=any(ip in ipaddress.IPv4Network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))
    if not (value.scheme=='http' and allowed and not value.username and not value.password
            and value.path in ('','/') and not value.query and not value.fragment and value.port):
        raise ValueError('Specify a private LAN HTTP origin with an explicit port and no path/credentials')
    policy=ET.Element('network-security-config')
    ET.SubElement(policy,'base-config',cleartextTrafficPermitted='false')
    domain=ET.SubElement(policy,'domain-config',cleartextTrafficPermitted='true')
    ET.SubElement(domain,'domain',includeSubdomains='false').text=str(ip)
    output.parent.mkdir(parents=True,exist_ok=True)
    ET.indent(policy)
    ET.ElementTree(policy).write(output,encoding='utf-8',xml_declaration=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--origin',required=True)
    parser.add_argument('--output',type=Path,default=Path(__file__).resolve().parents[1]/'android/warehouse-app/app/src/officeLan/res/xml/network_security_config.xml')
    args=parser.parse_args();generate(args.origin,args.output)
    print('Office LAN network policy generated for one explicit host')
