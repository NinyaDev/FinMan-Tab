import unittest
from clients.table_capacity import expansion_requests


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.table={'tableId':'1','range':{'sheetId':7,'startRowIndex':25,'endRowIndex':43,
                                         'startColumnIndex':8,'endColumnIndex':10}}

    def test_total_is_moved_outside_data_and_style_is_one_row(self):
        footer={**self.table['range'],'startRowIndex':42}
        rule={'ranges':[footer],'booleanRule':{'condition':{'type':'CUSTOM_FORMULA'}}}
        requests=expansion_requests(self.table,[['Total','=SUM(J27:J42)']], [rule])
        self.assertEqual(requests[1]['updateCells']['range']['endRowIndex'],52)
        self.assertEqual(requests[2]['updateCells']['rows'][0]['values'][1]['userEnteredValue'],
                         {'formulaValue':'=SUM(J27:J52)'})
        self.assertEqual(requests[3]['updateConditionalFormatRule']['rule']['ranges'][0]['startRowIndex'],52)

    def test_occupied_space_or_custom_formula_is_not_overwritten(self):
        for rows in ([['Total','=SUM(J27:J42)'],['Personal note']], [['Total','=AVERAGE(J27:J42)']],
                     [['Total','=SUM(A1:A5)']], [['Total','=SUM(J:J)']],
                     [['Total','=SUM(J27:J42,100)']], [['Total','=SUM(Other!J27:J42)']]):
            with self.assertRaises(ValueError): expansion_requests(self.table,rows,[])

    def test_current_table_structured_total_is_supported(self):
        table={**self.table,'name':'Card_Noviembre',
               'columnProperties':[{'columnIndex':1,'columnName':'Amount'}]}
        requests=expansion_requests(table,[['Total','=SUM(Card_Noviembre[Amount])']],[])
        self.assertEqual(requests[2]['updateCells']['rows'][0]['values'][1]['userEnteredValue'],
                         {'formulaValue':'=SUM(J27:J52)'})

    def test_structured_total_survives_repeated_native_footer_expansion(self):
        table={**self.table,'name':'Card_Noviembre',
               'rowsProperties':{'footerColorStyle':{'rgbColor':{'red':1,'green':0.9}}},
               'columnProperties':[{'columnIndex':1,'columnName':'Amount'}]}
        for expected_end in (53,63):
            old_end=table['range']['endRowIndex']
            for formula in ('=SUM(Card_Noviembre[Amount])',f'=SUM(J27:J{old_end-1})'):
                with self.subTest(end=expected_end,formula=formula):
                    requests=expansion_requests(table,[['TOTAL',formula]],[])
                    # Sheets owns the native footer: never clear, rewrite or move its cells.
                    self.assertEqual(requests,[{'updateTable':{'table':{
                        'tableId':table['tableId'],
                        'range':{**table['range'],'endRowIndex':expected_end}},'fields':'range'}}])
            update=requests[0]['updateTable']
            table={**table,'range':update['table']['range']}

    def test_native_footer_still_refuses_occupied_space_and_custom_totals(self):
        table={**self.table,'rowsProperties':{'footerColorStyle':{'rgbColor':{}}}}
        for rows in ([['TOTAL','=SUM(J27:J42)'],['Personal note',7]],
                     [['TOTAL','=SUM(J27:J42)+10']]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                expansion_requests(table,rows,[])

    def test_other_table_or_column_structured_total_is_rejected(self):
        table={**self.table,'name':'Card_Noviembre',
               'columnProperties':[{'columnIndex':1,'columnName':'Amount'}]}
        for formula in ('=SUM(Other[Amount])','=SUM(Card_Noviembre[Other])',
                        '=SUM(Card_Noviembre[Amount])+10'):
            with self.subTest(formula=formula), self.assertRaises(ValueError):
                expansion_requests(table,[['TOTAL',formula]],[])
