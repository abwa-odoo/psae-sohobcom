from odoo import _, models, fields
from odoo.exceptions import UserError
from odoo.osv import expression
from odoo.tools.misc import format_date, get_lang
from datetime import timedelta
from collections import defaultdict
import json


class PartnerLedgerCustomHandler(models.AbstractModel):
    _inherit = 'account.partner.ledger.report.handler'

    def _build_partner_lines(self, report, options, level_shift=0):
        lines = []

        totals_by_column_group = {
            column_group_key: {
                total: 0.0
                for total in ['debit', 'credit', 'balance', 'amount_currency_debit', 'amount_currency_credit', 'amount_currency_balance']
            }
            for column_group_key in options['column_groups']
        }

        search_filter = options.get('filter_search_bar') or ''
        accept_unknown_in_filter = search_filter.lower() in self._get_no_partner_line_label().lower()
        for partner_currency, results in self._query_partners(options):
            partner, currency = partner_currency
            if self.env.context.get('print_mode') and search_filter and not partner and not accept_unknown_in_filter:
                # When printing and searching for a specific partner, make it so we only show its lines, not the 'Unknown Partner' one, that would be
                # shown in case a misc entry with no partner was reconciled with one of the target partner's entries.
                continue

            partner_values = defaultdict(dict)
            for column_group_key in options['column_groups']:
                partner_sum = results.get(column_group_key, {})

                partner_values[column_group_key]['debit'] = partner_sum.get('debit', 0.0)
                partner_values[column_group_key]['credit'] = partner_sum.get('credit', 0.0)
                partner_values[column_group_key]['balance'] = partner_sum.get('balance', 0.0)
                partner_values[column_group_key]['amount_currency_debit'] = partner_sum.get('amount_currency_debit', 0.0)
                partner_values[column_group_key]['amount_currency_credit'] = partner_sum.get('amount_currency_credit', 0.0)
                partner_values[column_group_key]['amount_currency_balance'] = partner_sum.get('amount_currency_balance', 0.0)

                totals_by_column_group[column_group_key]['debit'] += partner_values[column_group_key]['debit']
                totals_by_column_group[column_group_key]['credit'] += partner_values[column_group_key]['credit']
                totals_by_column_group[column_group_key]['balance'] += partner_values[column_group_key]['balance']
                totals_by_column_group[column_group_key]['amount_currency_debit'] += partner_values[column_group_key]['amount_currency_debit']
                totals_by_column_group[column_group_key]['amount_currency_credit'] += partner_values[column_group_key]['amount_currency_credit']
                totals_by_column_group[column_group_key]['amount_currency_balance'] += partner_values[column_group_key]['amount_currency_balance']

            lines.append(self._get_report_line_partners(options, partner_currency, partner_values, level_shift=level_shift))

        return lines, totals_by_column_group

    def _query_partners(self, options):
        """ Executes the queries and performs all the computation.
        :return:        A list of tuple ((partner, currency), column_group_values) sorted by the table's model _order:
                        - partner is a res.parter record (or None for unknown partner).
                        - currency is a res.currency record.
                        - column_group_values is a dict(column_group_key, fetched_values), where
                            - column_group_key is a string identifying a column group, like in options['column_groups']
                            - fetched_values is a dictionary containing:
                                - sum:                              {'debit': float, 'credit': float, 'balance': float}
                                - (optional) initial_balance:       {'debit': float, 'credit': float, 'balance': float}
                                - (optional) lines:                 [line_vals_1, line_vals_2, ...]
        """
        def assign_sum(row):
            fields_to_assign = ['balance', 'debit', 'credit', 'amount_currency_debit', 'amount_currency_credit', 'amount_currency_balance']
            if any(not company_currency.is_zero(row[field]) for field in ['balance', 'debit', 'credit']):
                groupby_key = (row['groupby_partner'], row['groupby_currency'])
                groupby_partners.setdefault(groupby_key, defaultdict(lambda: defaultdict(float)))
                for field in fields_to_assign:
                    groupby_partners[groupby_key][row['column_group_key']][field] += row[field]

        company_currency = self.env.company.currency_id

        # Execute the queries and dispatch the results.
        query, params = self._get_query_sums(options)

        groupby_partners = {}

        self._cr.execute(query, params)
        for res in self._cr.dictfetchall():
            assign_sum(res)

        # Correct the sums per partner, for the lines without partner reconciled with a line having a partner
        query, params = self._get_sums_without_partner(options)

        self._cr.execute(query, params)
        totals = {}
        for total_field in ['debit', 'credit', 'balance']:
            totals[total_field] = {col_group_key: 0 for col_group_key in options['column_groups']}

        for row in self._cr.dictfetchall():
            totals['debit'][row['column_group_key']] += row['debit']
            totals['credit'][row['column_group_key']] += row['credit']
            totals['balance'][row['column_group_key']] += row['balance']

            groupby_key = (row['groupby_partner'], row['groupby_currency'])
            if groupby_key not in groupby_partners:
                continue

            assign_sum(row)

        # Handle unknown partner with currency grouping
        unknown_partner_keys = [(None, currency_id) for currency_id in set(key[1] for key in groupby_partners.keys() if key[0] is None)]
        for partner_id, currency_id in unknown_partner_keys:
            if (partner_id, currency_id) in groupby_partners:
                # Debit/credit are inverted for the unknown partner as the computation is made regarding the balance of the known partner
                for column_group_key in options['column_groups']:
                    groupby_partners[(partner_id, currency_id)][column_group_key]['debit'] += totals['credit'][column_group_key]
                    groupby_partners[(partner_id, currency_id)][column_group_key]['credit'] += totals['debit'][column_group_key]
                    groupby_partners[(partner_id, currency_id)][column_group_key]['balance'] -= totals['balance'][column_group_key]

        # Retrieve the partners and currencies to browse.
        partner_ids = list(set(key[0] for key in groupby_partners.keys() if key[0] is not None))
        currency_ids = list(set(key[1] for key in groupby_partners.keys() if key[1] is not None))
        
        if partner_ids:
            partners = self.env['res.partner'].with_context(active_test=False, prefetch_fields=False).search([('id', 'in', partner_ids)])
        else:
            partners = []
            
        if currency_ids:
            currencies = self.env['res.currency'].browse(currency_ids)
        else:
            currencies = []

        # Create partner-currency combinations
        result = []
        for (partner_id, currency_id), values in groupby_partners.items():
            partner = None if partner_id is None else partners.filtered(lambda p: p.id == partner_id)
            currency = None if currency_id is None else currencies.filtered(lambda c: c.id == currency_id)
            result.append(((partner, currency), values))

        return result

    def _get_query_sums(self, options):
        """ Construct a query retrieving all the aggregated sums to build the report. It includes:
        - sums for all partners grouped by currency.
        - sums for the initial balances.
        :param options:             The report options.
        :return:                    (query, params)
        """
        params = []
        queries = []
        report = self.env.ref('account_reports.partner_ledger_report')

        # Create the currency table.
        ct_query = self.env['res.currency']._get_query_currency_table(options)
        for column_group_key, column_group_options in report._split_options_per_column_group(options).items():
            tables, where_clause, where_params = report._query_get(column_group_options, 'normal')
            params.append(column_group_key)
            params += where_params
            queries.append(f"""
                SELECT
                    account_move_line.partner_id                                                          AS groupby_partner,
                    COALESCE(account_move_line.currency_id, account_move_line.company_currency_id)        AS groupby_currency,
                    %s                                                                                    AS column_group_key,
                    SUM(ROUND(account_move_line.debit * currency_table.rate, currency_table.precision))   AS debit,
                    SUM(ROUND(account_move_line.credit * currency_table.rate, currency_table.precision))  AS credit,
                    SUM(ROUND(account_move_line.balance * currency_table.rate, currency_table.precision)) AS balance,
                    SUM(CASE WHEN account_move_line.debit > 0 THEN account_move_line.amount_currency ELSE 0 END) AS amount_currency_debit,
                    SUM(CASE WHEN account_move_line.credit > 0 THEN account_move_line.amount_currency ELSE 0 END) AS amount_currency_credit,
                    SUM(account_move_line.amount_currency) AS amount_currency_balance
                FROM {tables}
                LEFT JOIN {ct_query} ON currency_table.company_id = account_move_line.company_id
                WHERE {where_clause}
                GROUP BY account_move_line.partner_id, COALESCE(account_move_line.currency_id, account_move_line.company_currency_id)
            """)

        return ' UNION ALL '.join(queries), params

    def _get_initial_balance_values(self, partner_currency_ids, options):
        queries = []
        params = []
        report = self.env.ref('account_reports.partner_ledger_report')
        ct_query = self.env['res.currency']._get_query_currency_table(options)
        
        # Extract partner_ids and currency_ids from the partner_currency_ids list
        partner_ids = [pc_id[0] for pc_id in partner_currency_ids if pc_id[0] is not None]
        currency_ids = [pc_id[1] for pc_id in partner_currency_ids if pc_id[1] is not None]
        
        for column_group_key, column_group_options in report._split_options_per_column_group(options).items():
            # Get sums for the initial balance.
            # period: [('date' <= options['date_from'] - 1)]
            new_options = self._get_options_initial_balance(column_group_options)
            
            domain = []
            if partner_ids:
                domain.append(('partner_id', 'in', partner_ids))
            if currency_ids:
                domain.append(('currency_id', 'in', currency_ids))
                
            tables, where_clause, where_params = report._query_get(new_options, 'normal', domain=domain)
            params.append(column_group_key)
            params += where_params
            queries.append(f"""
                SELECT
                    account_move_line.partner_id,
                    COALESCE(account_move_line.currency_id, account_move_line.company_currency_id)        AS currency_id,
                    %s                                                                                    AS column_group_key,
                    SUM(ROUND(account_move_line.debit * currency_table.rate, currency_table.precision))   AS debit,
                    SUM(ROUND(account_move_line.credit * currency_table.rate, currency_table.precision))  AS credit,
                    SUM(ROUND(account_move_line.balance * currency_table.rate, currency_table.precision)) AS balance,
                    SUM(CASE WHEN account_move_line.debit > 0 THEN account_move_line.amount_currency ELSE 0 END) AS amount_currency_debit,
                    SUM(CASE WHEN account_move_line.credit > 0 THEN account_move_line.amount_currency ELSE 0 END) AS amount_currency_credit,
                    SUM(account_move_line.amount_currency) AS amount_currency_balance
                FROM {tables}
                LEFT JOIN {ct_query} ON currency_table.company_id = account_move_line.company_id
                WHERE {where_clause}
                GROUP BY account_move_line.partner_id, COALESCE(account_move_line.currency_id, account_move_line.company_currency_id)
            """)

        self._cr.execute(" UNION ALL ".join(queries), params)

        init_balance_by_col_group = {
            (partner_id, currency_id): {column_group_key: {} for column_group_key in options['column_groups']}
            for partner_id, currency_id in partner_currency_ids
        }
        for result in self._cr.dictfetchall():
            key = (result['partner_id'], result['currency_id'])
            if key in init_balance_by_col_group:
                init_balance_by_col_group[key][result['column_group_key']] = result

        return init_balance_by_col_group

    def _get_sums_without_partner(self, options):
        """ Get the sum of lines without partner reconciled with a line with a partner, grouped by partner and currency. Those lines
        should be considered as belonging to the partner for the reconciled amount as it may clear some of the partner
        invoice/bill and they have to be accounted in the partner balance."""
        queries = []
        params = []
        report = self.env.ref('account_reports.partner_ledger_report')
        ct_query = self.env['res.currency']._get_query_currency_table(options)
        for column_group_key, column_group_options in report._split_options_per_column_group(options).items():
            tables, where_clause, where_params = report._query_get(column_group_options, 'normal')
            params += [
                column_group_key,
                column_group_options['date']['date_to'],
                *where_params,
            ]
            queries.append(f"""
                SELECT
                    %s                                                                                                     AS column_group_key,
                    aml_with_partner.partner_id                                                                            AS groupby_partner,
                    COALESCE(aml_with_partner.currency_id, aml_with_partner.company_currency_id)                           AS groupby_currency,
                    COALESCE(SUM(CASE WHEN aml_with_partner.balance > 0 THEN 0 ELSE ROUND(
                            partial.amount * currency_table.rate, currency_table.precision) END), 0)                       AS debit, 
                    COALESCE(SUM(CASE WHEN aml_with_partner.balance < 0 THEN 0 ELSE ROUND(
                            partial.amount * currency_table.rate, currency_table.precision) END), 0)                       AS credit, 
                    COALESCE(SUM(- sign(aml_with_partner.balance) * ROUND(
                            partial.amount * currency_table.rate, currency_table.precision)), 0)                           AS balance,
                    COALESCE(SUM(CASE WHEN aml_with_partner.balance > 0 THEN 0 ELSE partial.debit_amount_currency END), 0)       AS amount_currency_debit,
                    COALESCE(SUM(CASE WHEN aml_with_partner.balance < 0 THEN 0 ELSE partial.credit_amount_currency END), 0)       AS amount_currency_credit,
                    COALESCE(SUM(- sign(aml_with_partner.balance) * partial.amount), 0)                               AS amount_currency_balance
                FROM {tables}
                JOIN account_partial_reconcile partial
                    ON account_move_line.id = partial.debit_move_id OR account_move_line.id = partial.credit_move_id
                JOIN account_move_line aml_with_partner ON
                    (aml_with_partner.id = partial.debit_move_id OR aml_with_partner.id = partial.credit_move_id)
                    AND aml_with_partner.partner_id IS NOT NULL
                LEFT JOIN {ct_query} ON currency_table.company_id = account_move_line.company_id
                WHERE partial.max_date <= %s AND {where_clause}
                    AND account_move_line.partner_id IS NULL
                GROUP BY aml_with_partner.partner_id, COALESCE(aml_with_partner.currency_id, aml_with_partner.company_currency_id)
            """)

        return " UNION ALL ".join(queries), params

    def _get_aml_values(self, options, partner_currency_ids, offset=0, limit=None):
        rslt = {(partner_id, currency_id): [] for partner_id, currency_id in partner_currency_ids}

        partner_ids_wo_none = [pc_id[0] for pc_id in partner_currency_ids if pc_id[0] is not None]
        currency_ids_wo_none = [pc_id[1] for pc_id in partner_currency_ids if pc_id[1] is not None]
        
        directly_linked_aml_partner_clauses = []
        directly_linked_aml_partner_params = []
        directly_linked_aml_currency_clauses = []
        directly_linked_aml_currency_params = []
        
        indirectly_linked_aml_partner_params = []
        indirectly_linked_aml_currency_params = []
        
        indirectly_linked_aml_partner_clause = 'aml_with_partner.partner_id IS NOT NULL'
        indirectly_linked_aml_currency_clause = 'aml_with_partner.currency_id IS NOT NULL'
        
        if None in [pc_id[0] for pc_id in partner_currency_ids]:
            directly_linked_aml_partner_clauses.append('account_move_line.partner_id IS NULL')
        if partner_ids_wo_none:
            directly_linked_aml_partner_clauses.append('account_move_line.partner_id IN %s')
            directly_linked_aml_partner_params.append(tuple(partner_ids_wo_none))
            indirectly_linked_aml_partner_clause = 'aml_with_partner.partner_id IN %s'
            indirectly_linked_aml_partner_params.append(tuple(partner_ids_wo_none))
            
        if None in [pc_id[1] for pc_id in partner_currency_ids]:
            directly_linked_aml_currency_clauses.append('COALESCE(account_move_line.currency_id, account_move_line.company_currency_id) IS NULL')
        if currency_ids_wo_none:
            directly_linked_aml_currency_clauses.append('COALESCE(account_move_line.currency_id, account_move_line.company_currency_id) IN %s')
            directly_linked_aml_currency_params.append(tuple(currency_ids_wo_none))
            indirectly_linked_aml_currency_clause = 'COALESCE(aml_with_partner.currency_id, aml_with_partner.company_currency_id) IN %s'
            indirectly_linked_aml_currency_params.append(tuple(currency_ids_wo_none))
            
        directly_linked_aml_partner_clause = '(' + ' OR '.join(directly_linked_aml_partner_clauses) + ')'
        directly_linked_aml_currency_clause = '(' + ' OR '.join(directly_linked_aml_currency_clauses) + ')'

        ct_query = self.env['res.currency']._get_query_currency_table(options)
        queries = []
        all_params = []
        lang = self.env.lang or get_lang(self.env).code
        journal_name = f"COALESCE(journal.name->>'{lang}', journal.name->>'en_US')" if \
            self.pool['account.journal'].name.translate else 'journal.name'
        account_name = f"COALESCE(account.name->>'{lang}', account.name->>'en_US')" if \
            self.pool['account.account'].name.translate else 'account.name'
        report = self.env.ref('account_reports.partner_ledger_report')
        for column_group_key, group_options in report._split_options_per_column_group(options).items():
            tables, where_clause, where_params = report._query_get(group_options, 'strict_range')

            all_params += [
                column_group_key,
                *where_params,
                *directly_linked_aml_partner_params,
                *directly_linked_aml_currency_params,
                column_group_key,
                *indirectly_linked_aml_partner_params,
                *indirectly_linked_aml_currency_params,
                *where_params,
                group_options['date']['date_from'],
                group_options['date']['date_to'],
            ]

            # For the move lines directly linked to this partner
            queries.append(f'''
                SELECT
                    account_move_line.id,
                    account_move_line.date,
                    account_move_line.date_maturity,
                    account_move_line.name,
                    account_move_line.ref,
                    account_move_line.company_id,
                    account_move_line.account_id,
                    account_move_line.payment_id,
                    account_move_line.partner_id,
                    account_move_line.currency_id,
                    account_move_line.amount_currency,
                    account_move_line.matching_number,
                    ROUND(account_move_line.debit * currency_table.rate, currency_table.precision)   AS debit,
                    ROUND(account_move_line.credit * currency_table.rate, currency_table.precision)  AS credit,
                    ROUND(account_move_line.balance * currency_table.rate, currency_table.precision) AS balance,
                    CASE WHEN account_move_line.debit > 0 THEN account_move_line.amount_currency ELSE 0 END AS amount_currency_debit,
                    CASE WHEN account_move_line.credit > 0 THEN account_move_line.amount_currency ELSE 0 END AS amount_currency_credit,
                    account_move_line.amount_currency AS amount_currency_balance,
                    account_move.name                                                                AS move_name,
                    account_move.move_type                                                           AS move_type,
                    account.code                                                                     AS account_code,
                    {account_name}                                                                   AS account_name,
                    journal.code                                                                     AS journal_code,
                    {journal_name}                                                                   AS journal_name,
                    %s                                                                               AS column_group_key,
                    'directly_linked_aml'                                                            AS key,
                    0                                                                                AS partial_id,
                    COALESCE(account_move_line.currency_id, account_move_line.company_currency_id) AS groupby_currency
                FROM {tables}
                JOIN account_move ON account_move.id = account_move_line.move_id
                LEFT JOIN {ct_query} ON currency_table.company_id = account_move_line.company_id
                LEFT JOIN res_company company               ON company.id = account_move_line.company_id
                LEFT JOIN res_partner partner               ON partner.id = account_move_line.partner_id
                LEFT JOIN account_account account           ON account.id = account_move_line.account_id
                LEFT JOIN account_journal journal           ON journal.id = account_move_line.journal_id
                WHERE {where_clause} AND {directly_linked_aml_partner_clause} AND {directly_linked_aml_currency_clause}
                ORDER BY account_move_line.date, account_move_line.id
            ''')

            # For the move lines linked to no partner, but reconciled with this partner. They will appear in grey in the report
            queries.append(f'''
                SELECT
                    account_move_line.id,
                    account_move_line.date,
                    account_move_line.date_maturity,
                    account_move_line.name,
                    account_move_line.ref,
                    account_move_line.company_id,
                    account_move_line.account_id,
                    account_move_line.payment_id,
                    aml_with_partner.partner_id,
                    account_move_line.currency_id,
                    account_move_line.amount_currency,
                    account_move_line.matching_number,
                    CASE WHEN aml_with_partner.balance > 0 THEN 0 ELSE ROUND(
                        partial.amount * currency_table.rate, currency_table.precision
                    ) END                                                                               AS debit, 
                    CASE WHEN aml_with_partner.balance < 0 THEN 0 ELSE ROUND(
                        partial.amount * currency_table.rate, currency_table.precision
                    ) END                                                                               AS credit, 
                    - sign(aml_with_partner.balance) * ROUND(
                        partial.amount * currency_table.rate, currency_table.precision
                    )                                                                                   AS balance,
                    CASE WHEN aml_with_partner.balance > 0 THEN 0 ELSE partial.debit_amount_currency END      AS amount_currency_debit,
                    CASE WHEN aml_with_partner.balance < 0 THEN 0 ELSE partial.credit_amount_currency END      AS amount_currency_credit,
                    - sign(aml_with_partner.balance) * partial.amount AS amount_currency_balance, 
                    account_move.name                                                                   AS move_name,
                    account_move.move_type                                                              AS move_type,
                    account.code                                                                        AS account_code,
                    {account_name}                                                                      AS account_name,
                    journal.code                                                                        AS journal_code,
                    {journal_name}                                                                      AS journal_name,
                    %s                                                                                  AS column_group_key,
                    'indirectly_linked_aml'                                                             AS key,
                    partial.id                                                                          AS partial_id,
                    COALESCE(aml_with_partner.currency_id, aml_with_partner.company_currency_id)        AS groupby_currency
                FROM {tables}
                    LEFT JOIN {ct_query} ON currency_table.company_id = account_move_line.company_id,
                    account_partial_reconcile partial,
                    account_move,
                    account_move_line aml_with_partner,
                    account_journal journal,
                    account_account account
                WHERE
                    (account_move_line.id = partial.debit_move_id OR account_move_line.id = partial.credit_move_id)
                    AND account_move_line.partner_id IS NULL
                    AND account_move.id = account_move_line.move_id
                    AND (aml_with_partner.id = partial.debit_move_id OR aml_with_partner.id = partial.credit_move_id)
                    AND {indirectly_linked_aml_partner_clause}
                    AND {indirectly_linked_aml_currency_clause}
                    AND journal.id = account_move_line.journal_id
                    AND account.id = account_move_line.account_id
                    AND {where_clause}
                    AND partial.max_date BETWEEN %s AND %s
                ORDER BY account_move_line.date, account_move_line.id
            ''')

        query = '(' + ') UNION ALL ('.join(queries) + ')'

        if offset:
            query += ' OFFSET %s '
            all_params.append(offset)

        if limit:
            query += ' LIMIT %s '
            all_params.append(limit)

        self._cr.execute(query, all_params)
        for aml_result in self._cr.dictfetchall():
            if aml_result['key'] == 'indirectly_linked_aml':
                # Append the line to the partner found through the reconciliation.
                key = (aml_result['partner_id'], aml_result['groupby_currency'])
                if key in rslt:
                    rslt[key].append(aml_result)

                # Balance it with an additional line in the Unknown Partner section but having reversed amounts.
                unknown_key = (None, aml_result['groupby_currency'])
                if unknown_key in rslt:
                    rslt[unknown_key].append({
                        **aml_result,
                        'debit': aml_result['credit'],
                        'credit': aml_result['debit'],
                        'balance': -aml_result['balance'],
                        'amount_currency_debit': aml_result['amount_currency_credit'],
                        'amount_currency_credit': aml_result['amount_currency_debit'],
                        'amount_currency_balance': -aml_result['amount_currency_balance'],
                    })
            else:
                key = (aml_result['partner_id'], aml_result['groupby_currency'])
                rslt[key].append(aml_result)

        return rslt

    def _get_report_line_partners(self, options, partner_currency, partner_values, level_shift=0):
        partner, currency = partner_currency
        company_currency = self.env.company.currency_id
        unfold_all = (self._context.get('print_mode') and not options.get('unfolded_lines')) or options.get('unfold_all')

        unfoldable = False
        column_values = []
        report = self.env['account.report']
        for column in options['columns']:
            col_expr_label = column['expression_label']
            value = partner_values[column['column_group_key']].get(col_expr_label)

            if col_expr_label in ['amount_currency_debit', 'amount_currency_credit', 'amount_currency_balance']:
                # For foreign currency amounts, use the partner's currency for formatting
                if currency and currency != company_currency and value != 0:
                    formatted_value = report.format_value(value, currency=currency, figure_type=column['figure_type'], blank_if_zero=column['blank_if_zero'])
                else:
                    formatted_value = report.format_value(value, figure_type=column['figure_type'], blank_if_zero=column['blank_if_zero'])
            elif col_expr_label in {'debit', 'credit', 'balance'}:
                formatted_value = report.format_value(value, figure_type=column['figure_type'], blank_if_zero=column['blank_if_zero'])
            else:
                formatted_value = report.format_value(value, figure_type=column['figure_type']) if value is not None else value

            unfoldable = unfoldable or (col_expr_label in ('debit', 'credit') and not company_currency.is_zero(value))

            # Determine column class based on expression label
            col_class = 'number'

            column_values.append({
                'name': formatted_value,
                'no_format': value,
                'class': col_class
            })

        # Create line ID with both partner and currency
        if partner:
            line_id = report._get_generic_line_id('res.partner', partner.id, markup=f'currency_{currency.id if currency else "company"}')
        else:
            line_id = report._get_generic_line_id('res.partner', None, markup=f'no_partner_currency_{currency.id if currency else "company"}')

        # Create partner name with currency
        partner_name = partner.name if partner else self._get_no_partner_line_label()
        if currency and currency != company_currency:
            partner_name += f' ({currency.name})'

        return {
            'id': line_id,
            'name': partner_name[:128],
            'columns': column_values,
            'level': 2 + level_shift,
            'trust': partner.trust if partner else None,
            'unfoldable': unfoldable,
            'unfolded': line_id in options['unfolded_lines'] or unfold_all,
            'expand_function': '_report_expand_unfoldable_line_partner_ledger',
        }

    def _report_expand_unfoldable_line_partner_ledger(self, line_dict_id, groupby, options, progress, offset, unfold_all_batch_data=None):
        def init_load_more_progress(line_dict):
            return {
                column['column_group_key']: line_col.get('no_format', 0)
                for column, line_col in  zip(options['columns'], line_dict['columns'])
                if column['expression_label'] == 'balance'
            }

        report = self.env.ref('account_reports.partner_ledger_report')
        markup, model, record_id = report._parse_line_id(line_dict_id)[-1]

        if model != 'res.partner':
            raise UserError(_("Wrong ID for partner ledger line to expand: %s", line_dict_id))

        # Extract currency from markup
        currency_id = None
        if 'currency_' in markup:
            currency_part = markup.split('currency_')[1]
            if currency_part != 'company':
                currency_id = int(currency_part)
        elif 'no_partner_currency_' in markup:
            currency_part = markup.split('no_partner_currency_')[1]
            if currency_part != 'company':
                currency_id = int(currency_part)

        prefix_groups_count = 0
        for markup, dummy1, dummy2 in report._parse_line_id(line_dict_id):
            if markup.startswith('groupby_prefix_group:'):
                prefix_groups_count += 1
        level_shift = prefix_groups_count * 2

        lines = []

        # Get initial balance
        if offset == 0:
            partner_currency_id = (record_id, currency_id)
            if unfold_all_batch_data:
                init_balance_by_col_group = unfold_all_batch_data['initial_balances'][partner_currency_id]
            else:
                init_balance_by_col_group = self._get_initial_balance_values([partner_currency_id], options)[partner_currency_id]
            initial_balance_line = report._get_partner_and_general_ledger_initial_balance_line(options, line_dict_id, init_balance_by_col_group, level_shift=level_shift)
            if initial_balance_line:
                lines.append(initial_balance_line)

                # For the first expansion of the line, the initial balance line gives the progress
                progress = init_load_more_progress(initial_balance_line)

        limit_to_load = report.load_more_limit + 1 if report.load_more_limit and not self._context.get('print_mode') else None

        if unfold_all_batch_data:
            aml_results = unfold_all_batch_data['aml_values'][partner_currency_id]
        else:
            aml_results = self._get_aml_values(options, [partner_currency_id], offset=offset, limit=limit_to_load)[partner_currency_id]

        has_more = False
        treated_results_count = 0
        next_progress = progress
        for result in aml_results:
            if not self._context.get('print_mode') and report.load_more_limit and treated_results_count == report.load_more_limit:
                # We loaded one more than the limit on purpose: this way we know we need a "load more" line
                has_more = True
                break

            new_line = self._get_report_line_move_line(options, result, line_dict_id, next_progress, level_shift=level_shift)
            lines.append(new_line)
            next_progress = init_load_more_progress(new_line)
            treated_results_count += 1

        return {
            'lines': lines,
            'offset_increment': treated_results_count,
            'has_more': has_more,
            'progress': json.dumps(next_progress)
        }

    def _custom_unfold_all_batch_data_generator(self, report, options, lines_to_expand_by_function):
        partner_currency_ids_to_expand = []

        # Regular case
        for line_dict in lines_to_expand_by_function.get('_report_expand_unfoldable_line_partner_ledger', []):
            markup, model, model_id = self.env['account.report']._parse_line_id(line_dict['id'])[-1]
            if model == 'res.partner':
                # Extract currency from markup
                currency_id = None
                if 'currency_' in markup:
                    currency_part = markup.split('currency_')[1]
                    if currency_part != 'company':
                        currency_id = int(currency_part)
                partner_currency_ids_to_expand.append((model_id, currency_id))
            elif markup == 'no_partner':
                # Extract currency from markup for unknown partner
                currency_id = None
                if 'no_partner_currency_' in markup:
                    currency_part = markup.split('no_partner_currency_')[1]
                    if currency_part != 'company':
                        currency_id = int(currency_part)
                partner_currency_ids_to_expand.append((None, currency_id))

        # In case prefix groups are used
        no_partner_line_label = self._get_no_partner_line_label().upper()
        partner_prefix_domains = []
        for line_dict in lines_to_expand_by_function.get('_report_expand_unfoldable_line_partner_ledger_prefix_group', []):
            prefix = report._get_prefix_groups_matched_prefix_from_line_id(line_dict['id'])
            partner_prefix_domains.append([('name', '=ilike', f'{prefix}%')])

            # amls without partners are regrouped "Unknown Partner", which is also used to create prefix groups
            if no_partner_line_label.startswith(prefix):
                partner_currency_ids_to_expand.append((None, None))

        if partner_prefix_domains:
            partner_ids = self.env['res.partner'].with_context(active_test=False).search(expression.OR(partner_prefix_domains)).ids
            # For prefix groups, we need to get all currencies for these partners
            currency_ids = self.env['account.move.line'].search([
                ('partner_id', 'in', partner_ids)
            ]).mapped('currency_id').ids
            for partner_id in partner_ids:
                for currency_id in currency_ids:
                    partner_currency_ids_to_expand.append((partner_id, currency_id))

        return {
            'initial_balances': self._get_initial_balance_values(partner_currency_ids_to_expand, options) if partner_currency_ids_to_expand else {},

            # load_more_limit cannot be passed to this call, otherwise it won't be applied per partner but on the whole result.
            # We gain perf from batching, but load every result, even if the limit restricts them later.
            'aml_values': self._get_aml_values(options, partner_currency_ids_to_expand) if partner_currency_ids_to_expand else {},
        }

    def _report_expand_unfoldable_line_partner_ledger_prefix_group(self, line_dict_id, groupby, options, progress, offset, unfold_all_batch_data=None):
        report = self.env['account.report'].browse(options['report_id'])
        matched_prefix = report._get_prefix_groups_matched_prefix_from_line_id(line_dict_id)

        prefix_domain = [('partner_id.name', '=ilike', f'{matched_prefix}%')]
        if self._get_no_partner_line_label().upper().startswith(matched_prefix):
            prefix_domain = expression.OR([prefix_domain, [('partner_id', '=', None)]])

        expand_options = {
            **options,
            'forced_domain': options.get('forced_domain', []) + prefix_domain
        }
        parent_level = len(matched_prefix) * 2
        partner_lines, dummy = self._build_partner_lines(report, expand_options, level_shift=parent_level)

        for partner_line in partner_lines:
            partner_line['id'] = report._build_subline_id(line_dict_id, partner_line['id'])
            partner_line['parent_id'] = line_dict_id

        lines = report._regroup_lines_by_name_prefix(
            options,
            partner_lines,
            '_report_expand_unfoldable_line_partner_ledger_prefix_group',
            parent_level,
            matched_prefix=matched_prefix,
            parent_line_dict_id=line_dict_id,
        )

        return {
            'lines': lines,
            'offset_increment': len(lines),
            'has_more': False,
        }

    def _get_report_line_move_line(self, options, aml_query_result, partner_line_id, init_bal_by_col_group, level_shift=0):
        if aml_query_result['payment_id']:
            caret_type = 'account.payment'
        else:
            caret_type = 'account.move.line'

        columns = []
        report = self.env['account.report']
        for column in options['columns']:
            col_expr_label = column['expression_label']
            if col_expr_label not in aml_query_result:
                raise UserError(_("The column '%s' is not available for this report.", col_expr_label))
            if col_expr_label == 'ref':
                col_value = report._format_aml_name(aml_query_result['name'], aml_query_result['ref'], aml_query_result['move_name'])
            elif col_expr_label in ['amount_currency_debit', 'amount_currency_credit', 'amount_currency_balance']:
                col_value = aml_query_result[col_expr_label] if column['column_group_key'] == aml_query_result['column_group_key'] else None
            else:
                col_value = aml_query_result[col_expr_label] if column['column_group_key'] == aml_query_result['column_group_key'] else None

            if col_value is None:
                columns.append({})
            else:
                col_class = 'number'

                if col_expr_label == 'date_maturity':
                    formatted_value = format_date(self.env, fields.Date.from_string(col_value))
                    col_class = 'date'
                elif col_expr_label == 'amount_currency':
                    currency = self.env['res.currency'].browse(aml_query_result['currency_id'])
                    formatted_value = report.format_value(col_value, currency=currency, figure_type=column['figure_type'])
                elif col_expr_label in ['amount_currency_debit', 'amount_currency_credit', 'amount_currency_balance']:
                    currency = self.env['res.currency'].browse(aml_query_result['currency_id'])
                    formatted_value = report.format_value(col_value, currency=currency, figure_type=column['figure_type'])
                elif col_expr_label == 'balance':
                    col_value += init_bal_by_col_group[column['column_group_key']]
                    formatted_value = report.format_value(col_value, figure_type=column['figure_type'], blank_if_zero=column['blank_if_zero'])
                else:
                    if col_expr_label == 'ref':
                        col_class = 'o_account_report_line_ellipsis'
                    elif col_expr_label not in ('debit', 'credit'):
                        col_class = ''
                    formatted_value = report.format_value(col_value, figure_type=column['figure_type'])

                columns.append({
                    'name': formatted_value,
                    'no_format': col_value,
                    'class': col_class,
                })

        return {
            'id': report._get_generic_line_id('account.move.line', aml_query_result['id'], parent_line_id=partner_line_id, markup=aml_query_result['partial_id']),
            'parent_id': partner_line_id,
            'name': format_date(self.env, aml_query_result['date']),
            'class': 'text-muted' if aml_query_result['key'] == 'indirectly_linked_aml' else 'text',  # do not format as date to prevent text centering
            'columns': columns,
            'caret_options': caret_type,
            'level': 4 + level_shift,
        }

    def _get_report_line_total(self, options, totals_by_column_group):
        column_values = []
        report = self.env['account.report']
        for column in options['columns']:
            col_expr_label = column['expression_label']
            value = totals_by_column_group[column['column_group_key']].get(column['expression_label'])

            if col_expr_label in {'debit', 'credit', 'balance'}:
                # Main columns use company currency
                formatted_value = report.format_value(value, figure_type=column['figure_type'], blank_if_zero=False)
            elif col_expr_label in {'amount_currency_debit', 'amount_currency_credit', 'amount_currency_balance'}:
                # Foreign currency columns - these should show company currency symbol since they're totals
                formatted_value = report.format_value(value, figure_type=column['figure_type'], blank_if_zero=False)
            else:
                formatted_value = report.format_value(value, figure_type=column['figure_type']) if value else None

            # Determine column class based on expression label
            col_class = 'number'
            
            column_values.append({
                'name': formatted_value,
                'no_format': value,
                'class': col_class
            })

        return {
            'id': report._get_generic_line_id(None, None, markup='total'),
            'name': _('Total'),
            'class': 'total',
            'level': 1,
            'columns': column_values,
        }
