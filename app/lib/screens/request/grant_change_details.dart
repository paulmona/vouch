import 'package:flutter/material.dart';
import 'package:vouch_api/api.dart';

import '../../text/shown_text.dart';

/// A change to a grant, field by field. Used on the approval card and on a
/// notice. For a change, the fields that differ come first, each with its
/// value before and after; the rest follow as they are.
class GrantChangeDetails extends StatelessWidget {
  const GrantChangeDetails({super.key, required this.change});

  final GrantChange change;

  /// "Address", "Headers an agent may send", ...: the fields that differ
  /// between before and after. Empty unless the grant was changed.
  static List<String> changedFields(GrantChange g) {
    final b = g.before;
    final a = g.after;
    if (b == null || a == null) return const [];
    return [
      for (final f in _fields)
        if (f.value(b) != f.value(a)) f.label,
    ];
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final scheme = theme.colorScheme;
    final b = change.before;
    final a = change.after;
    final label = theme.textTheme.labelMedium?.copyWith(
      color: scheme.onSurfaceVariant,
    );
    final value = theme.textTheme.bodyLarge;

    Widget plain(String name, String v) => Padding(
      padding: const EdgeInsets.only(top: 16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(name, style: label),
          const SizedBox(height: 2),
          Text(v, style: value),
        ],
      ),
    );

    Widget differs(String name, String before, String after) => Padding(
      padding: const EdgeInsets.only(top: 16),
      child: DecoratedBox(
        decoration: BoxDecoration(
          border: Border(left: BorderSide(color: scheme.primary, width: 3)),
        ),
        child: Padding(
          padding: const EdgeInsets.only(left: 12),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                '$name (changed)',
                style: label?.copyWith(
                  color: scheme.primary,
                  fontWeight: FontWeight.w700,
                ),
              ),
              const SizedBox(height: 4),
              Text('Before', style: label),
              Text(
                before,
                style: value?.copyWith(color: scheme.onSurfaceVariant),
              ),
              const SizedBox(height: 4),
              Text('After', style: label),
              Text(after, style: value?.copyWith(fontWeight: FontWeight.w600)),
            ],
          ),
        ),
      ),
    );

    final children = <Widget>[];
    if (b != null && a != null) {
      final changed = [
        for (final f in _fields)
          if (f.value(b) != f.value(a)) f,
      ];
      if (changed.isEmpty) {
        children.add(plain('What changes', 'Nothing that is shown here.'));
      }
      for (final f in changed) {
        children.add(differs(f.label, f.value(b), f.value(a)));
      }
      for (final f in _fields) {
        if (f.value(b) == f.value(a)) children.add(plain(f.label, f.value(a)));
      }
    } else if (a ?? b case final s?) {
      for (final f in _fields) {
        children.add(plain(f.label, f.value(s)));
      }
    }
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: children,
    );
  }
}

/// The address a grant sends its key to, as the phone shows it.
String shownUpstreamHost(GrantSnapshot s) => ShownText.host(s.upstreamHost);

typedef _Field = ({String label, String Function(GrantSnapshot) value});

String _list(List<String> l) =>
    l.isEmpty ? 'None' : l.map(ShownText.oneLine).join(', ');

String _longest(GrantSnapshotRulesInnerLongestEnum l) => switch (l) {
  GrantSnapshotRulesInnerLongestEnum.always => 'phone may allow always',
  GrantSnapshotRulesInnerLongestEnum.timed => 'phone may allow for a time',
  _ => 'phone may allow once',
};

final List<_Field> _fields = [
  (label: 'Key sent to', value: shownUpstreamHost),
  (label: 'Address', value: (s) => ShownText.oneLine(s.upstream)),
  (
    label: 'Description',
    value: (s) => switch (s.description) {
      null => 'None',
      final d => ShownText.oneLine(d),
    },
  ),
  (label: 'Key from', value: (s) => ShownText.oneLine(s.secretRef)),
  (label: 'Key sent as', value: (s) => ShownText.oneLine(s.auth)),
  (label: 'Agents', value: (s) => _list(s.agents)),
  (label: 'Headers an agent may send', value: (s) => _list(s.forward)),
  (
    label: 'Rules',
    value: (s) => s.rules.isEmpty
        ? 'None'
        : [
            for (final r in s.rules)
              '${ShownText.oneLine(r.name)}: ${_list(r.matches)} '
                  '(${_longest(r.longest)})',
          ].join('\n'),
  ),
];
