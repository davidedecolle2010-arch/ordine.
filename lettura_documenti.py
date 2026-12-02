"""Read supported document text for local archive search."""
import re
import zipfile
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path

class DocumentReadError(Exception):
    """An expected reason why a suggestion cannot be generated."""


def _read_office_xml(archive, info):
    # Bound each decompressed member before XML parsing; never extract to disk.
    if info.file_size > 4 * 1024 * 1024:
        raise DocumentReadError('Il file Office è troppo complesso da analizzare.')
    xml = archive.read(info)
    if b'<!DOCTYPE' in xml.upper() or b'<!ENTITY' in xml.upper():
        raise DocumentReadError('Impossibile leggere il file Office.')
    return ET.fromstring(xml)


def _extract_office_text(ext, data):
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > 5000:
                raise DocumentReadError('Il file Office è troppo complesso da analizzare.')
            names = {item.filename: item for item in infos}
            result = []
            if ext == '.pptx':
                slides = [item for item in infos if re.fullmatch(r'ppt/slides/slide[0-9]+\.xml', item.filename)]
                slides.sort(key=lambda item: int(re.search(r'slide([0-9]+)\.xml$', item.filename).group(1)))
                for item in slides[:10]:
                    root = _read_office_xml(archive, item)
                    result.extend(node.text or '' for node in root.iter('{http://schemas.openxmlformats.org/drawingml/2006/main}t'))
                    if sum(map(len, result)) >= 12000: break
            else:
                ns = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
                shared = []
                if 'xl/sharedStrings.xml' in names:
                    root = _read_office_xml(archive, names['xl/sharedStrings.xml'])
                    shared = [''.join(node.text or '' for node in item.iter(ns+'t')) for item in root.iter(ns+'si')]
                sheets = [item for item in infos if re.fullmatch(r'xl/worksheets/sheet[0-9]+\.xml', item.filename)]
                sheets.sort(key=lambda item: int(re.search(r'sheet([0-9]+)\.xml$', item.filename).group(1)))
                total = 0
                for item in sheets[:10]:
                    root = _read_office_xml(archive, item)
                    for cell in root.iter(ns+'c'):
                        value = cell.find(ns+'v')
                        content = ''
                        if cell.get('t') == 'inlineStr':
                            content = ''.join(node.text or '' for node in cell.iter(ns+'t'))
                        elif value is not None and value.text:
                            if cell.get('t') == 's':
                                index = int(value.text)
                                if 0 <= index < len(shared): content = shared[index]
                            else: content = value.text
                        if content:
                            result.append(content[:12000-total])
                            total += len(result[-1]) + 1
                        if total >= 12000: break
                    if total >= 12000: break
            return '\n'.join(result)[:12000]
    except DocumentReadError:
        raise
    except (KeyError, zipfile.BadZipFile, ET.ParseError, OSError, RuntimeError, ValueError, OverflowError):
        raise DocumentReadError('Impossibile leggere questo file Office.')


def extract_document_text(name, data):
    """Read supported text, Office documents and text-based PDFs, without OCR."""
    ext = Path(name).suffix.lower()
    if ext in ('.txt', '.md', '.csv', '.json', '.xml', '.html', '.htm', '.yaml', '.yml', '.log', '.ini', '.py', '.js', '.css', '.sql'):
        try:
            text = data[:2 * 1024 * 1024].decode('utf-8-sig')
        except UnicodeDecodeError:
            raise DocumentReadError('Il testo del file non è leggibile.')
    elif ext == '.docx':
        try:
            with zipfile.ZipFile(BytesIO(data)) as archive:
                info = archive.getinfo('word/document.xml')
                if info.file_size > 4 * 1024 * 1024:
                    raise DocumentReadError('Il documento Word è troppo complesso da analizzare.')
                xml = archive.read(info)
            if b'<!DOCTYPE' in xml.upper() or b'<!ENTITY' in xml.upper():
                raise DocumentReadError('Impossibile leggere questo documento Word.')
            root = ET.fromstring(xml)
            namespace = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
            text = '\n'.join(''.join(node.text or '' for node in paragraph.iter(namespace + 't'))
                             for paragraph in root.iter(namespace + 'p'))
        except DocumentReadError:
            raise
        except (KeyError, zipfile.BadZipFile, ET.ParseError, OSError, RuntimeError, ValueError):
            raise DocumentReadError('Impossibile leggere questo documento Word.')
    elif ext in ('.xlsx', '.pptx'):
        text = _extract_office_text(ext, data)
    elif ext == '.pdf':
        try:
            from pypdf import PdfReader
        except ImportError:
            raise DocumentReadError('Lettura PDF non disponibile: installa la dipendenza pypdf.')
        try:
            reader = PdfReader(BytesIO(data), strict=False)
            if reader.is_encrypted:
                raise DocumentReadError('Il PDF è protetto da password.')
            text = ''
            for i, page in enumerate(reader.pages):
                if i >= 10 or len(text) >= 12000:
                    break
                text += (page.extract_text() or '')[:12000] + '\n'
        except DocumentReadError:
            raise
        except Exception:
            raise DocumentReadError('Impossibile leggere questo PDF.')
    else:
        raise DocumentReadError('Non riesco ancora a leggere questo tipo di file. Scegli la cartella manualmente.')
    text = text.replace('\x00', '').strip()[:12000]
    if len(text) < 30:
        raise DocumentReadError('Non trovo abbastanza testo leggibile. Le scansioni richiedono OCR, non ancora disponibile.')
    return text


