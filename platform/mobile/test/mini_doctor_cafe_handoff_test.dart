import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:ilovemini/mini_doctor_cafe_handoff.dart';

void main() {
  testWidgets('manual validation permits copying and never reports posted', (tester) async {
    final clipboard = <String>[];
    tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
      SystemChannels.platform,
      (call) async {
        if (call.method == 'Clipboard.setData') {
          clipboard.add((call.arguments as Map)['text'] as String);
        }
        return null;
      },
    );
    addTearDown(() => tester.binding.defaultBinaryMessenger
        .setMockMethodCallHandler(SystemChannels.platform, null));
    var validated = false;
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: MiniDoctorCafeHandoff(
          initialTitle: '와이퍼 질문',
          initialBody: '소음 확인 부탁드립니다.',
          validate: (title, body) async {
            validated = true;
            expect(title, '와이퍼 질문');
            expect(body, '소음 확인 부탁드립니다.');
            return {'status': 'manual'};
          },
        ),
      ),
    ));
    expect(find.text('제목 복사'), findsNothing);
    await tester.ensureVisible(find.byType(CheckboxListTile));
    await tester.tap(find.byType(CheckboxListTile));
    await tester.ensureVisible(find.text('초안 확인'));
    await tester.tap(find.text('초안 확인'));
    await tester.pumpAndSettle();
    expect(validated, true);
    await tester.ensureVisible(find.text('제목 복사'));
    await tester.tap(find.text('제목 복사'));
    await tester.pumpAndSettle();
    expect(clipboard, ['와이퍼 질문']);
    expect(find.textContaining('카페에서 직접 등록해야 합니다.'), findsOneWidget);
    await tester.enterText(find.byType(TextField).first, '수정한 제목');
    await tester.pumpAndSettle();
    expect(find.text('제목 복사'), findsNothing);
  });

  testWidgets('unknown prior outcome does not enable copy or repost', (tester) async {
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: MiniDoctorCafeHandoff(
          initialTitle: '와이퍼 질문',
          initialBody: '소음 확인 부탁드립니다.',
          validate: (_, _) async => {'status': 'unknown'},
        ),
      ),
    ));
    await tester.ensureVisible(find.byType(CheckboxListTile));
    await tester.tap(find.byType(CheckboxListTile));
    await tester.ensureVisible(find.text('초안 확인'));
    await tester.tap(find.text('초안 확인'));
    await tester.pumpAndSettle();
    expect(find.text('제목 복사'), findsNothing);
    expect(find.text('카페에서 기존 글 확인'), findsOneWidget);
    expect(find.textContaining('중복 글을 올리지 말고'), findsOneWidget);
  });
}
