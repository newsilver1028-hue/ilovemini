import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:url_launcher/url_launcher.dart';

import 'api_client.dart';

/// Present from an existing Mini Doctor question draft screen with its signed
/// note token. This dialog never submits an article or a photo to Naver.
Future<void> showMiniDoctorCafeHandoff(
  BuildContext context, {
  required ApiClient api,
  required String ticket,
  required String title,
  required String body,
}) =>
    showDialog<void>(
      context: context,
      builder: (_) => MiniDoctorCafeHandoff(
        initialTitle: title,
        initialBody: body,
        validate: (title, body) => api.validateMiniDoctorCafeDraft(
          ticket: ticket,
          title: title,
          body: body,
        ),
      ),
    );

const _board = 'https://m.cafe.naver.com/ca-fe/web/cafes/13071593/menus/81';
const _articleBase = 'https://m.cafe.naver.com/ca-fe/web/cafes/13071593/articles/';

class MiniDoctorCafeHandoff extends StatefulWidget {
  const MiniDoctorCafeHandoff({
    super.key,
    required this.initialTitle,
    required this.initialBody,
    required this.validate,
  });

  final String initialTitle;
  final String initialBody;
  final Future<Map<String, dynamic>> Function(String title, String body) validate;

  @override
  State<MiniDoctorCafeHandoff> createState() => _MiniDoctorCafeHandoffState();
}

class _MiniDoctorCafeHandoffState extends State<MiniDoctorCafeHandoff> {
  late final TextEditingController _title;
  late final TextEditingController _body;
  String _status = '';
  String _article = '';
  String _message = '개인정보를 제거하고 내용을 확인해 주세요. 카페에서 직접 등록해야 합니다.';
  bool _busy = false;
  bool _confirmed = false;

  @override
  void initState() {
    super.initState();
    _title = TextEditingController(text: widget.initialTitle);
    _body = TextEditingController(text: widget.initialBody);
  }

  @override
  void dispose() {
    _title.dispose();
    _body.dispose();
    super.dispose();
  }

  void _edited(String _) {
    setState(() {
      _status = '';
      _article = '';
      _confirmed = false;
      _message = '수정한 내용을 다시 확인해 주세요.';
    });
  }

  Future<void> _validate() async {
    if (_busy || !_confirmed) return;
    setState(() => _busy = true);
    try {
      final result = await widget.validate(_title.text.trim(), _body.text.trim());
      if (!mounted) return;
      setState(() {
        _status = result['status']?.toString() ?? '';
        _article = result['article']?.toString() ?? '';
        switch (_status) {
          case 'manual':
            _message = '확인했습니다. 제목과 본문을 각각 복사해 카페에 붙여 넣고 직접 등록해 주세요. 아직 게시되지 않았습니다.';
            break;
          case 'posted':
            _message = '이 질문의 기존 API 게시 결과가 있습니다. 다시 작성하지 말고 기존 글을 확인해 주세요.';
            break;
          case 'unknown':
          case 'sending':
            _message = '이전 게시 결과를 확인해야 합니다. 중복 글을 올리지 말고 카페에서 먼저 확인해 주세요.';
            break;
          default:
            _message = '초안을 확인하지 못했습니다. 내용과 연결 상태를 확인해 주세요.';
        }
      });
    } catch (_) {
      if (mounted) {
        setState(() {
          _status = '';
          _message = '제목, 본문, 개인정보 또는 연결 상태를 다시 확인해 주세요.';
        });
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _copy(String text, String label) async {
    if (_status != 'manual' || _busy) return;
    try {
      await Clipboard.setData(ClipboardData(text: text.trim()));
      if (mounted) setState(() => _message = '$label 복사 완료. 카페에서 직접 등록해야 합니다.');
    } catch (_) {
      if (mounted) setState(() => _message = '복사하지 못했습니다. 내용을 직접 선택해 복사해 주세요.');
    }
  }

  Future<void> _open() async {
    final article = _status == 'posted' && RegExp(r'^[1-9][0-9]{0,22}$').hasMatch(_article);
    final uri = Uri.parse(article ? '$_articleBase$_article' : _board);
    bool opened = false;
    try {
      opened = await launchUrl(uri, mode: LaunchMode.externalApplication);
      if (!opened) opened = await launchUrl(uri, mode: LaunchMode.platformDefault);
    } catch (_) {
      // A visible, selectable official HTTPS URL is always available below.
    }
    if (mounted) {
      setState(() => _message = opened
          ? (_status == 'manual' ? '카페에서 직접 붙여 넣고 등록해 주세요. 아직 게시 완료가 아닙니다.' : '카페에서 기존 글을 확인해 주세요.')
          : '카페를 열지 못했습니다. 아래 주소를 복사해 브라우저에서 열어 주세요.');
    }
  }

  @override
  Widget build(BuildContext context) {
    final manual = _status == 'manual';
    final history = ['posted', 'sending', 'unknown'].contains(_status);
    return AlertDialog(
      title: const Text('미니박사 질문 직접 작성'),
      content: SingleChildScrollView(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            TextField(
              controller: _title,
              enabled: !_busy && !history,
              maxLength: 80,
              decoration: const InputDecoration(labelText: '제목'),
              onChanged: _edited,
            ),
            TextField(
              controller: _body,
              enabled: !_busy && !history,
              maxLines: 6,
              maxLength: 2500,
              decoration: const InputDecoration(labelText: '본문'),
              onChanged: _edited,
            ),
            const Text('사진은 개인정보가 보이지 않는지 확인한 후 카페에서 직접 첨부해 주세요.'),
            CheckboxListTile(
              contentPadding: EdgeInsets.zero,
              title: const Text('내용과 개인정보를 확인했습니다.'),
              value: _confirmed,
              onChanged: _busy || history ? null : (value) => setState(() {
                _confirmed = value ?? false;
                _status = '';
              }),
            ),
            FilledButton(
              onPressed: _busy || !_confirmed || manual || history ? null : _validate,
              child: const Text('초안 확인'),
            ),
            if (manual) ...[
              OutlinedButton(onPressed: () => _copy(_title.text, '제목'), child: const Text('제목 복사')),
              OutlinedButton(onPressed: () => _copy(_body.text, '본문'), child: const Text('본문 복사')),
            ],
            if (manual || history) ...[
              FilledButton(onPressed: _open, child: Text(history ? '카페에서 기존 글 확인' : '미니박사 게시판 열기')),
              const SelectableText(_board),
            ],
            Text(_message),
          ],
        ),
      ),
      actions: [
        TextButton(onPressed: _busy ? null : () => Navigator.of(context).pop(), child: const Text('닫기')),
      ],
    );
  }
}
