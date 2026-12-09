import 'package:flutter/material.dart';
import 'package:vouch_api/api.dart';

import '../../model/decision.dart';
import '../../requests/request_kind.dart';
import '../../text/shown_text.dart';

/// What an API call asks for, under the headline: what it does, the API,
/// the endpoint, the rule, the agent's reason and the body as rows, with
/// the raw request one tap away.
class ApiCallDetails extends StatelessWidget {
  const ApiCallDetails({super.key, required this.request});

  final ApprovalRequest request;

  @override
  Widget build(BuildContext context) {
    final a = request.apiCall!;
    final theme = Theme.of(context);
    final scheme = theme.colorScheme;
    final label = theme.textTheme.labelMedium?.copyWith(
      color: scheme.onSurfaceVariant,
    );
    final mono = theme.textTheme.bodyLarge?.copyWith(fontFamily: 'monospace');

    Widget field(String name, Widget value) => Padding(
      padding: const EdgeInsets.only(top: 20),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(name, style: label),
          const SizedBox(height: 2),
          value,
        ],
      ),
    );

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          ShownText.oneLine(a.title),
          style: theme.textTheme.titleLarge?.copyWith(
            fontWeight: FontWeight.w700,
          ),
        ),
        field(
          'API',
          Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(request.shownApiName, style: theme.textTheme.titleMedium),
              if (a.apiDescription case final d? when d.trim().isNotEmpty)
                Text(
                  ShownText.oneLine(d),
                  style: theme.textTheme.bodyMedium?.copyWith(
                    color: scheme.onSurfaceVariant,
                  ),
                ),
            ],
          ),
        ),
        field('Call', Text(request.shownEndpoint, style: mono)),
        field(
          'Rule',
          Text(ShownText.oneLine(a.ruleName), style: theme.textTheme.bodyLarge),
        ),
        if (a.reason case final reason? when reason.trim().isNotEmpty)
          field(
            'Reason given by ${request.shownAgent}',
            // The agent's words, so styled as a quote, never as Vouch's.
            DecoratedBox(
              decoration: BoxDecoration(
                border: Border(
                  left: BorderSide(color: scheme.outlineVariant, width: 3),
                ),
              ),
              child: Padding(
                padding: const EdgeInsets.only(left: 12),
                child: Text(
                  '“${ShownText.oneLine(reason)}”',
                  style: theme.textTheme.bodyLarge?.copyWith(
                    fontStyle: FontStyle.italic,
                  ),
                ),
              ),
            ),
          ),
        if (a.bodyRows.isNotEmpty)
          field(
            'Body',
            Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                for (final row in a.bodyRows) _BodyRow(row: row),
                if (a.bodyRowsTruncated)
                  Padding(
                    padding: const EdgeInsets.only(top: 6),
                    child: Text(
                      'More fields than shown here. See the raw request.',
                      style: theme.textTheme.bodyMedium?.copyWith(
                        color: scheme.error,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                  ),
              ],
            ),
          ),
        if (a.raw case final raw?)
          Padding(
            padding: const EdgeInsets.only(top: 12),
            child: TextButton.icon(
              onPressed: () => Navigator.of(context).push(
                MaterialPageRoute<void>(
                  builder: (_) => RawRequestScreen(request: request, raw: raw),
                ),
              ),
              icon: const Icon(Icons.code),
              label: const Text('Raw request'),
            ),
          ),
      ],
    );
  }
}

class _BodyRow extends StatelessWidget {
  const _BodyRow({required this.row});

  final ApiCallBodyRowsInner row;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Padding(
      padding: const EdgeInsets.only(top: 6),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            ShownText.oneLine(row.label),
            style: theme.textTheme.labelLarge?.copyWith(
              color: theme.colorScheme.onSurfaceVariant,
            ),
          ),
          // A value may have line breaks; anything else hidden is marked.
          Text(
            row.value.isEmpty ? ShownText.blank : ShownText.lines(row.value),
            style: theme.textTheme.bodyLarge,
          ),
        ],
      ),
    );
  }
}

/// What "Allow for 1 hour" and "Always allow" cover, said before either is
/// chosen: later calls too, any that match the rule.
class ApiCallScope extends StatelessWidget {
  const ApiCallScope({super.key, required this.request});

  final ApprovalRequest request;

  /// Null when neither is offered.
  static String? text(ApprovalRequest r) {
    final a = r.apiCall;
    final offered = r.offered;
    final names = [
      if (offered.contains(Decision.timed)) '"Allow for ${r.timedLength}"',
      if (offered.contains(Decision.always)) '"Always allow"',
    ];
    if (a == null || names.isEmpty) return null;
    final matches = a.ruleMatches.map(ShownText.oneLine).join(', ');
    return '${names.join(' and ')} also allow${names.length == 1 ? 's' : ''} '
        'later calls by ${r.shownAgent} to ${r.shownApiName} that match '
        'this rule: $matches';
  }

  @override
  Widget build(BuildContext context) {
    final t = text(request);
    if (t == null) return const SizedBox.shrink();
    final theme = Theme.of(context);
    return Padding(
      padding: const EdgeInsets.fromLTRB(24, 8, 24, 0),
      child: Text(
        t,
        style: theme.textTheme.bodyMedium?.copyWith(
          color: theme.colorScheme.onSurfaceVariant,
        ),
      ),
    );
  }
}

/// The request body as the server holds it: the start of it, and plainly
/// marked when there is more, or only its type and size when it is binary.
class RawRequestScreen extends StatelessWidget {
  const RawRequestScreen({super.key, required this.request, required this.raw});

  final ApprovalRequest request;
  final ApiCallRaw raw;

  static const truncatedMark = 'Only the start of the body is shown.';

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final scheme = theme.colorScheme;
    final type = raw.contentType == null
        ? 'No content type'
        : ShownText.oneLine(raw.contentType!);
    final text = raw.text;
    return Scaffold(
      appBar: AppBar(title: const Text('Raw request')),
      body: SafeArea(
        child: ListView(
          padding: const EdgeInsets.all(24),
          children: [
            Text(
              request.shownEndpoint,
              style: theme.textTheme.titleMedium?.copyWith(
                fontFamily: 'monospace',
              ),
            ),
            const SizedBox(height: 8),
            Text(
              '$type, ${raw.sizeBytes} bytes',
              style: theme.textTheme.bodyMedium?.copyWith(
                color: scheme.onSurfaceVariant,
              ),
            ),
            if (raw.truncated) ...[
              const SizedBox(height: 16),
              Text(
                truncatedMark,
                style: theme.textTheme.bodyLarge?.copyWith(
                  color: scheme.error,
                  fontWeight: FontWeight.w600,
                ),
              ),
            ],
            const SizedBox(height: 16),
            if (raw.binary || text == null)
              Text('Binary body: not shown.', style: theme.textTheme.bodyLarge)
            else
              SelectableText(
                ShownText.lines(text),
                style: theme.textTheme.bodyMedium?.copyWith(
                  fontFamily: 'monospace',
                ),
              ),
            if (raw.truncated && !raw.binary) ...[
              const SizedBox(height: 8),
              Text(
                '… body continues, ${raw.sizeBytes} bytes in all',
                style: theme.textTheme.bodyMedium?.copyWith(
                  color: scheme.error,
                  fontWeight: FontWeight.w600,
                ),
              ),
            ],
          ],
        ),
      ),
    );
  }
}
