import io
import logging
from zipfile import BadZipFile

import pandas as pd
from fastapi import File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl.utils.exceptions import InvalidFileException
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)

KEYS = ['PO Number', 'Line Number']
COMPARE = ['Material Sku', 'PO Qty', 'Current Unit Price', 'Promised Date']
ROUTE_COLS = ['Shipping Origin', 'Ship to', 'MOT']
ACUMATICA_COLUMNS = {
    'Order Nbr': 'PO Number',
    'Line Nbr': 'Line Number',
    'Inventory CD': 'Material Sku',
    'Order Qty': 'PO Qty',
    'Avg. UnitCostUSD': 'Current Unit Price',
}

# Días naturales de tránsito, según las reglas originales.
TRANSIT_DAYS = {
    f'{origin}-{destination}-{mot}': days
    for origin in ('china', 'vietnam')
    for destination, modes in {
        'usa': {'ocean': 40, 'af': 14, 'fedex ie': 7},
        'uk': {'ocean': 50, 'af': 14, 'fedex ie': 7},
        'jp': {'ocean': 14, 'af': 10, 'fedex ie': 7},
    }.items()
    for mot, days in modes.items()
}
TRANSIT_DAYS.update({'china-usa-fblcl': 31, 'vietnam-usa-fblcl': 36})


def clean_text(series):
    return series.astype('string').str.strip().replace('', pd.NA)


def clean_number(series):
    values = clean_text(series).str.replace(',', '', regex=False)
    return pd.to_numeric(values, errors='coerce').replace(
        [float('inf'), float('-inf')], float('nan')
    )


def clean_date(series):
    # Pandas >= 2.0. Las fechas ambiguas se interpretan mes/día/año.
    return pd.to_datetime(
        clean_text(series), errors='coerce', format='mixed', dayfirst=False
    ).dt.normalize()


def require_columns(df, columns, source):
    missing = [column for column in columns if column not in df.columns]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"{source}: faltan columnas: {', '.join(missing)}",
        )


def prepare(df, source, invalid_rows):
    df = df.copy()
    df['Source Row'] = range(2, len(df) + 2)
    # Eliminar encabezados repetidos y filas completamente vacías.
    df = df.loc[
        ~clean_text(df['PO Number']).eq('PO Number').fillna(False)
        & ~df.drop(columns='Source Row').apply(
            lambda col: clean_text(col).isna()
        ).all(axis=1)
    ].copy()
    raw = df.copy()

    df['PO Number'] = clean_text(df['PO Number'])
    # Normaliza 001, 1 y 1.0 como la misma línea entera.
    # Conserva otros identificadores (por ejemplo 1.1 o 1A).
    df['Line Number'] = (
        clean_text(df['Line Number'])
        .str.replace(r'^(\d+)\.0+$', r'\1', regex=True)
        .str.replace(r'^0+(?=\d+$)', '', regex=True)
    )
    df['Material Sku'] = clean_text(df['Material Sku'])
    if source == 'OOR':
        df['Material Sku'] = df['Material Sku'].replace({
            'T-Tip Weights 4': 'T-TIPWEIGHT-4G',
            'T-Tip Weights 8': 'T-TIPWEIGHT-8G',
        })
    df['PO Qty'] = clean_number(df['PO Qty'])
    df['Current Unit Price'] = clean_number(df['Current Unit Price']).round(2)
    date_column = 'Shipped Date' if source == 'OOR' else 'Promised Date'
    df[date_column] = clean_date(df[date_column])

    # Registrar valores ausentes o inválidos con el contenido original.
    for column in KEYS + ['Material Sku', 'PO Qty', 'Current Unit Price', date_column]:
        bad = df[column].isna()
        if bad.any():
            issues = df.loc[bad, ['Source Row'] + KEYS].copy()
            issues['Source'] = source
            issues['Field'] = column
            issues['Original Value'] = raw.loc[bad, column]
            invalid_rows.append(issues)
    return df


def build_report(oor_bytes, acumatica_bytes):
    # Acepta el nombre original de la hoja, incluso con espacio final.
    with pd.ExcelFile(io.BytesIO(oor_bytes), engine='openpyxl') as workbook:
        names = [name for name in workbook.sheet_names if name.strip() == 'Open Orders']
        if len(names) != 1:
            raise HTTPException(400, detail="OOR: debe existir una sola hoja 'Open Orders'.")
        oor = pd.read_excel(workbook, sheet_name=names[0], dtype=str, keep_default_na=False)

    oor.columns = oor.columns.str.strip()
    base_columns = KEYS + ['Material Sku', 'PO Qty', 'Current Unit Price'] + ROUTE_COLS
    require_columns(oor, base_columns, 'OOR')

    # Preferir el encabezado conocido. Conservar la columna 14 como
    # respaldo del formato original, pues no conocemos su nombre real.
    if 'Shipped Date' in oor.columns:
        date_column = 'Shipped Date'
    elif len(oor.columns) >= 14 and oor.columns[13] not in base_columns:
        date_column = oor.columns[13]
    else:
        raise HTTPException(400, detail='OOR: no se encontró la columna de fecha de embarque.')
    oor = oor[base_columns + [date_column]].rename(columns={date_column: 'Shipped Date'})

    acumatica = pd.read_csv(
        io.BytesIO(acumatica_bytes), encoding='utf-16', sep='\t', dtype=str,
        keep_default_na=False,
    )
    acumatica.columns = acumatica.columns.str.strip()
    acumatica = acumatica.rename(columns=ACUMATICA_COLUMNS)
    require_columns(acumatica, KEYS + COMPARE, 'Acumatica')
    acumatica = acumatica[KEYS + COMPARE]

    invalid_rows = []
    oor = prepare(oor, 'OOR', invalid_rows)
    acumatica = prepare(acumatica, 'Acumatica', invalid_rows)

    origin = clean_text(oor['Shipping Origin']).str.lower()
    destination = clean_text(oor['Ship to']).str.lower()
    mot = clean_text(oor['MOT']).str.lower().str.replace(r'\s+', ' ', regex=True)
    oor['CONCAT'] = origin + '-' + destination + '-' + mot
    oor['Transit Days'] = oor['CONCAT'].map(TRANSIT_DAYS)
    # Supuesto: DIST se identifica por la columna MOT, no por CONCAT.
    oor.loc[mot.eq('dist').fillna(False), 'Transit Days'] = 0
    unknown_routes = oor.loc[oor['Transit Days'].isna()].copy()

    # Las rutas desconocidas no generan una fecha prometida inventada.
    arrival = oor['Shipped Date'] + pd.to_timedelta(oor['Transit Days'], unit='D')
    # Viernes de la misma semana o el siguiente si cae sábado/domingo.
    days_to_friday = (4 - arrival.dt.dayofweek) % 7
    oor['Promised Date'] = arrival + pd.to_timedelta(days_to_friday, unit='D')

    # Comparar únicamente claves completas. Reportar claves inválidas arriba.
    ac_valid = acumatica.dropna(subset=KEYS).copy()
    oor_valid = oor.dropna(subset=KEYS).copy()
    ac_po = acumatica['PO Number'].dropna().unique()
    oor_po = oor['PO Number'].dropna().unique()

    # Reportar órdenes completas faltantes, sin asumir que están cerradas.
    missing_ac = pd.DataFrame({'PO Number': sorted(set(oor_po) - set(ac_po))})
    missing_oor = pd.DataFrame({'PO Number': sorted(set(ac_po) - set(oor_po))})

    # Conservar el conteo de líneas por orden como información diagnóstica.
    line_counts = pd.concat([
        ac_valid.groupby('PO Number').size().rename('Acumatica Lines'),
        oor_valid.groupby('PO Number').size().rename('OOR Lines'),
    ], axis=1).fillna(0).astype(int).reset_index()
    line_counts = line_counts.loc[
        line_counts['PO Number'].isin(ac_po)
        & line_counts['PO Number'].isin(oor_po)
        & line_counts['Acumatica Lines'].ne(line_counts['OOR Lines'])
    ]

    # Regla de negocio: PO Number + Line Number debe ser único.
    # Los splits legítimos tienen números de línea diferentes.
    # Registrar todas las filas realmente duplicadas, incluso idénticas.
    def duplicate_lines(df, source):
        duplicated = df.loc[df.duplicated(KEYS, keep=False)].copy()
        duplicated['Source'] = source
        duplicated['Occurrences'] = duplicated.groupby(KEYS)['Source Row'].transform('size')
        duplicated['Error'] = 'Repeated line number within the same PO'
        return duplicated

    ac_dupes = duplicate_lines(ac_valid, 'Acumatica')
    oor_dupes = duplicate_lines(oor_valid, 'OOR')
    duplicate_line_numbers = pd.concat([oor_dupes, ac_dupes], ignore_index=True)
    duplicate_line_numbers = duplicate_line_numbers.sort_values(
        ['Source'] + KEYS + ['Source Row']
    )
    ambiguous_keys = duplicate_line_numbers[KEYS].drop_duplicates()

    # Excluir la clave inválida en ambas fuentes para evitar comparaciones
    # arbitrarias o falsas líneas faltantes. Las demás líneas se comparan.
    def isolate(df, source):
        marked = df.merge(ambiguous_keys.assign(Ambiguous=True), on=KEYS, how='left', validate='many_to_one')
        ambiguous = marked['Ambiguous'].notna()
        flagged = marked.loc[ambiguous].drop(columns='Ambiguous').assign(Source=source)
        unique = marked.loc[~ambiguous].drop(columns='Ambiguous')
        return unique, flagged

    ac_unique, ac_ambiguous = isolate(ac_valid, 'Acumatica')
    oor_unique, oor_ambiguous = isolate(oor_valid, 'OOR')
    blocked_lines = pd.concat([ac_ambiguous, oor_ambiguous], ignore_index=True)
    blocked_lines = blocked_lines.sort_values(KEYS + ['Source', 'Source Row'])

    compared = ac_unique.merge(
        oor_unique, on=KEYS, how='outer', suffixes=('_acumatica', '_OOR'),
        indicator=True, validate='one_to_one',
    )
    only_ac = compared.loc[compared['_merge'].eq('left_only') & compared['PO Number'].isin(oor_po)].copy()
    only_oor = compared.loc[compared['_merge'].eq('right_only') & compared['PO Number'].isin(ac_po)].copy()

    # Si la otra fuente contiene una línea sin identificador, la ausencia
    # de esa línea no puede confirmarse: enviarla a revisión por separado.
    ac_bad_line_po = acumatica.loc[acumatica['Line Number'].isna(), 'PO Number'].dropna()
    oor_bad_line_po = oor.loc[oor['Line Number'].isna(), 'PO Number'].dropna()
    uncertain_ac = only_ac['PO Number'].isin(oor_bad_line_po)
    uncertain_oor = only_oor['PO Number'].isin(ac_bad_line_po)
    uncertain = pd.concat([only_ac.loc[uncertain_ac], only_oor.loc[uncertain_oor]], ignore_index=True)
    missing_lines_oor = only_ac.loc[~uncertain_ac, KEYS + [f'{col}_acumatica' for col in COMPARE]]
    missing_lines_ac = only_oor.loc[~uncertain_oor, KEYS + [f'{col}_OOR' for col in COMPARE]]

    matched = compared.loc[compared['_merge'].eq('both')].copy()
    sheets = {
        'Missing_Acumatica': missing_ac,
        'Missing_OOR': missing_oor,
        'Missing_Lines_Acumatica': missing_lines_ac,
        'Missing_Lines_OOR': missing_lines_oor,
        'Line_Count_Differences': line_counts,
        'Duplicate_Line_Numbers': duplicate_line_numbers,
        'Blocked_Lines': blocked_lines,
        'Uncertain_Lines': uncertain,
    }

    # Comparar solo registros con ambos valores válidos; los nulos ya se
    # reportan en Invalid_Data o Unknown_Routes, no como falsas diferencias.
    for col in COMPARE:
        left = f'{col}_acumatica'
        right = f'{col}_OOR'
        mask = matched[left].notna() & matched[right].notna() & matched[left].ne(matched[right])
        cols = KEYS + ['Material Sku_acumatica', left, right]
        # Evitar repetir Material Sku_acumatica al comparar el propio SKU.
        cols = list(dict.fromkeys(cols))
        diff = matched.loc[mask.fillna(False), cols].copy()
        sheets[col.replace(' ', '_')] = diff

    sheets['Unknown_Routes'] = unknown_routes
    sheets['Invalid_Data'] = (
        pd.concat(invalid_rows, ignore_index=True) if invalid_rows else
        pd.DataFrame(columns=['Source Row'] + KEYS + ['Source', 'Field', 'Original Value'])
    )
    summary = pd.DataFrame([
        {'Metric': 'Acumatica rows', 'Value': len(acumatica)},
        {'Metric': 'OOR rows', 'Value': len(oor)},
        {'Metric': 'Matched unique lines', 'Value': len(matched)},
        {'Metric': 'OOR shipment date header', 'Value': str(date_column)},
        {'Metric': 'OOR shipment date selection', 'Value': 'By name' if date_column == 'Shipped Date' else 'Column 14 - verify header'},
        {'Metric': 'Duplicate keys OOR', 'Value': len(oor_dupes[KEYS].drop_duplicates())},
        {'Metric': 'Duplicate keys Acumatica', 'Value': len(ac_dupes[KEYS].drop_duplicates())},
        {'Metric': 'Ambiguous keys', 'Value': len(ambiguous_keys)},
        *[{'Metric': name, 'Value': len(df)} for name, df in sheets.items()],
    ])

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl', date_format='yyyy-mm-dd', datetime_format='yyyy-mm-dd') as writer:
        for name, df in {'Summary': summary, **sheets}.items():
            df.to_excel(writer, sheet_name=name, index=False)
            worksheet = writer.sheets[name]
            worksheet.freeze_panes = 'A2'
            worksheet.auto_filter.ref = worksheet.dimensions
            # Los valores importados son datos, no fórmulas de Excel.
            for row in worksheet.iter_rows(min_row=2):
                for cell in row:
                    if cell.data_type == 'f':
                        cell.data_type = 's'
    output.seek(0)
    return output


async def OOR2(
    file: UploadFile = File(...),       # OOR (Excel)
    file2: UploadFile = File(...),      # Acumatica (UTF-16, tabulaciones)
):
    if not file.filename or not file2.filename:
        raise HTTPException(400, detail='Debe proporcionar ambos archivos.')

    try:
        oor_bytes = await file.read()
        acumatica_bytes = await file2.read()
        if not oor_bytes or not acumatica_bytes:
            raise HTTPException(400, detail='Los archivos no pueden estar vacíos.')

        # Pandas/openpyxl son síncronos: evitar bloquear el event loop de FastAPI.
        output = await run_in_threadpool(build_report, oor_bytes, acumatica_bytes)
        return StreamingResponse(
            output,
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': 'attachment; filename="OOR2_Validation.xlsx"'},
        )
    except HTTPException:
        raise
    except UnicodeDecodeError as exc:
        raise HTTPException(400, detail='Error de codificación: se espera UTF-16 en Acumatica.') from exc
    except (pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise HTTPException(400, detail='Error al leer el archivo de Acumatica.') from exc
    except (BadZipFile, InvalidFileException) as exc:
        raise HTTPException(400, detail='El archivo OOR no es un Excel válido.') from exc
    except Exception as exc:
        logger.exception('Error al generar OOR2_Validation.xlsx')
        raise HTTPException(500, detail='Error interno al generar el reporte OOR.') from exc
