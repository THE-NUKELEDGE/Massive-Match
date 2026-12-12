import re
import xml.etree.ElementTree as ET


def sphereone_eligibility(preset, source=''):
    try:
        root = ET.fromstring(preset.rstrip(b'\0')) if isinstance(preset, bytes) else preset
    except (ET.ParseError, ValueError):
        return False, 'invalid_xml'
    descriptions = list(root.iter('ENTRYDESCR'))
    libraries = [node.get('library', '') for node in root.iter()]
    identities = ' '.join([str(source), root.tag, *libraries])
    if re.search(r'keyscape', identities, re.IGNORECASE):
        return False, 'keyscape'
    if root.tag != 'AmberPart' or root.find('SynthEngine') is None:
        return False, 'unsupported_format'
    versions = []
    for node in descriptions:
        for field in node.get('ATTRIB_VALUE_DATA', '').split(';'):
            key, sep, value = field.partition('=')
            if sep and key.strip().casefold() == 'version':
                versions.append(value.strip())
    if any('keyscape' in value.casefold() for value in versions):
        return False, 'keyscape'
    for value in versions:
        match = re.search(r'\bomnisphere\s+(\d+)(?:\.\d+)*\b', value, re.IGNORECASE)
        if match and int(match[1]) >= 2:
            return False, 'omnisphere_2_or_later'
    recognized = [bool(re.fullmatch(r'omnisphere\s+1(?:\.\d+)*\s+library|legacy',
                                    value, re.IGNORECASE)) for value in versions]
    if not versions or not all(recognized):
        return False, 'unknown_version'
    if any(value.casefold() != 'legacy' for value in versions):
        return True, 'omnisphere_1'
    return True, 'legacy'


def require_sphereone_preset(preset, source=''):
    allowed, reason = sphereone_eligibility(preset, source)
    if not allowed:
        raise ValueError(f'Excluded from Omnisphere 1 search: {reason} ({source or "preset"}).')


def trilian_eligibility(preset, source=''):
    try:
        root = ET.fromstring(preset.rstrip(b'\0')) if isinstance(preset, bytes) else preset
    except (ET.ParseError, ValueError):
        return False, 'invalid_xml'
    if root.tag != 'RubyPart' or root.find('SynthEngine') is None:
        return False, 'unsupported_format'
    return True, 'trilian'


def require_trilian_preset(preset, source=''):
    allowed, reason = trilian_eligibility(preset, source)
    if not allowed:
        raise ValueError(f'Not a Trilian patch: {reason} ({source or "preset"}).')
