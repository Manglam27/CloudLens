import 'dart:async';
import 'dart:io';
import 'dart:math';

import 'package:camera/camera.dart';
import 'package:flutter/material.dart';
import 'package:image_gallery_saver_plus/image_gallery_saver_plus.dart';
import 'package:photo_manager/photo_manager.dart';

/// A camera that behaves like the phone's own: pinch or tap 1×/2× to zoom,
/// tap to focus, flash, and front/back switching. Photos are saved to the
/// phone's photo library, so they appear at the top of the Local tab.
class CameraPage extends StatefulWidget {
  final List<CameraDescription> cameras;
  const CameraPage({super.key, required this.cameras});

  @override
  State<StatefulWidget> createState() => _CameraPageState();
}

class _CameraPageState extends State<CameraPage> with WidgetsBindingObserver {
  // iPhones list every lens as its own camera (wide, ultra wide, telephoto).
  // The main back lens and the front camera are used; the ultra wide lens is
  // offered as 0.5×, and everything above 1× is zoom on the main lens.
  late final CameraDescription? _backMain;
  late final CameraDescription? _backUltraWide;
  late final CameraDescription? _front;
  late CameraDescription _current;

  CameraController? _controller;
  int _generation = 0; // a newer start makes older, still-running ones give up
  String? _error;
  bool _accessDenied = false;

  // Zoom on the current lens.
  static const _zoomCap = 10.0; // beyond this a phone's digital zoom is only blur
  double _minZoom = 1, _maxZoom = 1, _zoom = 1, _pinchStartZoom = 1;
  bool _zoomBusy = false;
  double? _pendingZoom;
  bool _showZoomLabel = false;
  Timer? _zoomLabelTimer;

  // Focus.
  Offset? _focusRing; // where the user tapped, in preview coordinates
  Timer? _focusRingTimer;

  FlashMode _flash = FlashMode.off;
  bool _taking = false;
  bool _shutterFlash = false;
  File? _lastPhoto;

  @override
  void initState() {
    super.initState();
    final back = widget.cameras.where((c) => c.lensDirection == CameraLensDirection.back).toList();
    _backMain = _firstWhereOrNull(back, (c) => c.lensType == CameraLensType.wide) ??
        _firstWhereOrNull(back, (c) => c.lensType == CameraLensType.unknown) ??
        (back.isEmpty ? null : back.first);
    _backUltraWide = _firstWhereOrNull(back, (c) => c.lensType == CameraLensType.ultraWide);
    _front = _firstWhereOrNull(widget.cameras, (c) => c.lensDirection == CameraLensDirection.front);
    _current = _backMain ?? _front ?? widget.cameras.first;
    WidgetsBinding.instance.addObserver(this);
    _start(_current);
  }

  static CameraDescription? _firstWhereOrNull(List<CameraDescription> list, bool Function(CameraDescription) test) {
    for (final c in list) {
      if (test(c)) return c;
    }
    return null;
  }

  bool get _isFront => _current.lensDirection == CameraLensDirection.front;
  bool get _onUltraWide => _backUltraWide != null && _current == _backUltraWide;

  /// The zoom as the phone's camera app shows it: 0.5× on the ultra wide lens.
  double get _shownZoom => _onUltraWide ? 0.5 * _zoom : _zoom;

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // iOS takes the camera away while the app is in the background; a
    // controller kept across that shows a frozen or black preview.
    if (state == AppLifecycleState.inactive || state == AppLifecycleState.paused) {
      _stop();
    } else if (state == AppLifecycleState.resumed && _controller == null && !_accessDenied) {
      _start(_current, zoom: _zoom);
    }
  }

  Future<void> _stop() async {
    _generation++;
    final old = _controller;
    if (old == null) return;
    if (mounted) setState(() => _controller = null);
    await old.dispose();
  }

  Future<void> _start(CameraDescription camera, {double zoom = 1}) async {
    final generation = ++_generation;
    final old = _controller;
    if (mounted) {
      setState(() {
        _controller = null;
        _error = null;
        _current = camera;
      });
    }
    await old?.dispose();

    // veryHigh is 1080p: sharp enough to read text off a screen, and the
    // preview stays smooth on older iPhones.
    final controller = CameraController(camera, ResolutionPreset.veryHigh, enableAudio: false);
    try {
      await controller.initialize();
      if (generation != _generation || !mounted) {
        await controller.dispose();
        return;
      }
      final minZoom = await controller.getMinZoomLevel();
      final maxZoom = min(await controller.getMaxZoomLevel(), _zoomCap);
      final startZoom = zoom.clamp(minZoom, maxZoom).toDouble();
      if (startZoom != minZoom) await controller.setZoomLevel(startZoom);
      await _try(() => controller.setFocusMode(FocusMode.auto));
      await _try(() => controller.setExposureMode(ExposureMode.auto));
      await _try(() => controller.setFlashMode(_isFront ? FlashMode.off : _flash));
      if (generation != _generation || !mounted) {
        await controller.dispose();
        return;
      }
      setState(() {
        _controller = controller;
        _minZoom = minZoom;
        _maxZoom = max(minZoom, maxZoom);
        _zoom = startZoom;
        _accessDenied = false;
      });
    } on CameraException catch (e) {
      await controller.dispose();
      if (generation != _generation || !mounted) return;
      final denied = e.code.contains('AccessDenied') || e.code.contains('AccessRestricted');
      setState(() {
        _accessDenied = denied;
        _error = denied ? 'CloudLens needs camera access to take photos.' : 'The camera could not start (${e.code}).';
      });
    } catch (e) {
      await controller.dispose();
      if (generation != _generation || !mounted) return;
      setState(() => _error = 'The camera could not start.');
    }
  }

  /// Some lenses don't support every setting (the front camera has no flash).
  Future<void> _try(Future<void> Function() action) async {
    try {
      await action();
    } catch (e) {
      debugPrint('Camera setting not supported: $e');
    }
  }

  // ------------------------------------------------------------------ zoom
  void _setZoom(double zoom) {
    final controller = _controller;
    if (controller == null) return;
    _zoom = zoom.clamp(_minZoom, _maxZoom).toDouble();
    _flashZoomLabel();
    setState(() {});
    // Pinching fires many updates a second; send only the latest one.
    if (_zoomBusy) {
      _pendingZoom = _zoom;
      return;
    }
    _zoomBusy = true;
    () async {
      var next = _zoom;
      while (true) {
        await _try(() => controller.setZoomLevel(next));
        if (_pendingZoom == null || controller != _controller) break;
        next = _pendingZoom!;
        _pendingZoom = null;
      }
      _zoomBusy = false;
    }();
  }

  void _flashZoomLabel() {
    _showZoomLabel = true;
    _zoomLabelTimer?.cancel();
    _zoomLabelTimer = Timer(const Duration(milliseconds: 1200), () {
      if (mounted) setState(() => _showZoomLabel = false);
    });
  }

  /// The 0.5×, 1×, 2× buttons: 0.5× is the ultra wide lens, the rest zoom the main lens.
  Future<void> _selectZoom(double shown) async {
    if (shown < 1) {
      if (_backUltraWide != null && !_onUltraWide) await _start(_backUltraWide, zoom: 1);
      return;
    }
    if (_onUltraWide && _backMain != null) {
      await _start(_backMain, zoom: shown);
      _flashZoomLabel();
      return;
    }
    _setZoom(shown);
  }

  List<double> get _zoomStops {
    if (_isFront) return const [];
    final mainMax = _onUltraWide ? _zoomCap : _maxZoom;
    return [
      if (_backUltraWide != null) 0.5,
      1,
      if (mainMax >= 2) 2,
      if (mainMax >= 5) 5,
    ];
  }

  // ----------------------------------------------------------------- focus
  Future<void> _focusAt(Offset position, BoxConstraints box) async {
    final controller = _controller;
    if (controller == null) return;
    final point = Offset(
      (position.dx / box.maxWidth).clamp(0.0, 1.0),
      (position.dy / box.maxHeight).clamp(0.0, 1.0),
    );
    setState(() => _focusRing = position);
    _focusRingTimer?.cancel();
    _focusRingTimer = Timer(const Duration(milliseconds: 1500), () {
      if (mounted) setState(() => _focusRing = null);
    });
    if (controller.value.focusPointSupported) {
      await _try(() => controller.setFocusMode(FocusMode.auto));
      await _try(() => controller.setFocusPoint(point));
    }
    if (controller.value.exposurePointSupported) {
      await _try(() => controller.setExposureMode(ExposureMode.auto));
      await _try(() => controller.setExposurePoint(point));
    }
  }

  // ----------------------------------------------------------------- flash
  Future<void> _cycleFlash() async {
    final next = switch (_flash) {
      FlashMode.off => FlashMode.auto,
      FlashMode.auto => FlashMode.always,
      _ => FlashMode.off,
    };
    setState(() => _flash = next);
    final controller = _controller;
    if (controller != null) await _try(() => controller.setFlashMode(next));
  }

  IconData get _flashIcon => switch (_flash) {
        FlashMode.auto => Icons.flash_auto,
        FlashMode.always => Icons.flash_on,
        _ => Icons.flash_off,
      };

  // ---------------------------------------------------------------- switch
  Future<void> _switchCamera() async {
    if (_controller == null) return;
    final target = _isFront ? (_backMain ?? _backUltraWide) : _front;
    if (target == null) return;
    await _start(target);
  }

  bool get _canSwitch => _front != null && (_backMain != null || _backUltraWide != null);

  // --------------------------------------------------------------- capture
  Future<void> _takePhoto() async {
    final controller = _controller;
    if (controller == null || _taking || controller.value.isTakingPicture) return;
    final messenger = ScaffoldMessenger.of(context);
    setState(() {
      _taking = true;
      _shutterFlash = true;
    });
    Timer(const Duration(milliseconds: 120), () {
      if (mounted) setState(() => _shutterFlash = false);
    });
    try {
      final image = await controller.takePicture();
      final file = File(image.path);
      final result = await ImageGallerySaverPlus.saveImage(
        await file.readAsBytes(),
        quality: 95,
        name: "cloudlens_${DateTime.now().millisecondsSinceEpoch}",
      );
      if (!mounted) return;
      final saved = result['isSuccess'] == true || result['isSuccess'] == 1;
      setState(() => _lastPhoto = file);
      messenger.hideCurrentSnackBar();
      messenger.showSnackBar(SnackBar(
        duration: const Duration(seconds: 2),
        content: Text(saved
            ? 'Saved. It is at the top of the Local tab in Photos.'
            : 'The photo could not be saved to your library.'),
      ));
    } on CameraException catch (e) {
      messenger.showSnackBar(SnackBar(content: Text('Could not take the photo (${e.code}).')));
    } catch (e) {
      debugPrint('Taking a photo failed: $e');
      messenger.showSnackBar(const SnackBar(content: Text('Could not take the photo.')));
    } finally {
      if (mounted) setState(() => _taking = false);
    }
  }

  // ---------------------------------------------------------------- layout
  Widget _preview(CameraController controller) {
    return Center(
      child: CameraPreview(
        controller,
        child: LayoutBuilder(
          builder: (context, box) => GestureDetector(
            behavior: HitTestBehavior.opaque,
            onTapUp: (d) => _focusAt(d.localPosition, box),
            onScaleStart: (_) => _pinchStartZoom = _zoom,
            onScaleUpdate: (d) {
              if (d.pointerCount >= 2) _setZoom(_pinchStartZoom * d.scale);
            },
            child: Stack(children: [
              if (_focusRing != null)
                Positioned(
                  left: _focusRing!.dx - 36,
                  top: _focusRing!.dy - 36,
                  child: IgnorePointer(
                    child: Container(
                      width: 72,
                      height: 72,
                      decoration: BoxDecoration(
                        border: Border.all(color: Colors.amber, width: 2),
                        borderRadius: BorderRadius.circular(6),
                      ),
                    ),
                  ),
                ),
              if (_showZoomLabel)
                Align(
                  alignment: const Alignment(0, -0.85),
                  child: _pill(Text('${_formatZoom(_shownZoom)}×',
                      style: const TextStyle(color: Colors.amber, fontWeight: FontWeight.w600))),
                ),
            ]),
          ),
        ),
      ),
    );
  }

  static String _formatZoom(double z) {
    final rounded = (z * 10).round() / 10;
    return rounded == rounded.roundToDouble() ? rounded.toStringAsFixed(0) : rounded.toStringAsFixed(1);
  }

  Widget _pill(Widget child) => Container(
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
        decoration: BoxDecoration(color: Colors.black54, borderRadius: BorderRadius.circular(14)),
        child: child,
      );

  Widget _zoomButtons() {
    final stops = _zoomStops;
    if (stops.length < 2) return const SizedBox(height: 40);
    // The button nearest the current zoom is lit and shows the exact zoom.
    double nearest = stops.first;
    for (final s in stops) {
      if (_shownZoom >= s - 0.05) nearest = s;
    }
    return SizedBox(
      height: 40,
      child: Row(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          for (final s in stops)
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 4),
              child: GestureDetector(
                onTap: () => _selectZoom(s),
                child: Container(
                  width: 40,
                  height: 40,
                  alignment: Alignment.center,
                  decoration: const BoxDecoration(color: Colors.black54, shape: BoxShape.circle),
                  child: Text(
                    s == nearest ? '${_formatZoom(_shownZoom)}×' : (s == 0.5 ? '.5' : _formatZoom(s)),
                    style: TextStyle(
                      color: s == nearest ? Colors.amber : Colors.white,
                      fontSize: 12,
                      fontWeight: FontWeight.w600,
                    ),
                  ),
                ),
              ),
            ),
        ],
      ),
    );
  }

  Widget _controls() {
    return Container(
      color: Colors.black,
      padding: const EdgeInsets.fromLTRB(24, 12, 24, 20),
      child: Row(
        mainAxisAlignment: MainAxisAlignment.spaceBetween,
        children: [
          // Last photo taken.
          SizedBox(
            width: 52,
            height: 52,
            child: _lastPhoto == null
                ? null
                : ClipRRect(
                    borderRadius: BorderRadius.circular(8),
                    child: Image.file(_lastPhoto!, fit: BoxFit.cover, cacheWidth: 160),
                  ),
          ),
          GestureDetector(
            onTap: _takePhoto,
            child: Container(
              width: 74,
              height: 74,
              decoration: BoxDecoration(shape: BoxShape.circle, border: Border.all(color: Colors.white, width: 4)),
              child: Padding(
                padding: const EdgeInsets.all(4),
                child: AnimatedContainer(
                  duration: const Duration(milliseconds: 120),
                  decoration: BoxDecoration(
                    color: _taking ? Colors.white54 : Colors.white,
                    shape: BoxShape.circle,
                  ),
                ),
              ),
            ),
          ),
          SizedBox(
            width: 52,
            height: 52,
            child: _canSwitch
                ? IconButton(
                    onPressed: _switchCamera,
                    tooltip: 'Switch camera',
                    icon: const Icon(Icons.flip_camera_ios, color: Colors.white, size: 32),
                  )
                : null,
          ),
        ],
      ),
    );
  }

  Widget _message(String text) {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(24),
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          Text(text, textAlign: TextAlign.center, style: const TextStyle(color: Colors.white)),
          const SizedBox(height: 12),
          if (_accessDenied)
            ElevatedButton(onPressed: PhotoManager.openSetting, child: const Text('Open Settings'))
          else
            ElevatedButton(onPressed: () => _start(_current), child: const Text('Try again')),
        ]),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final controller = _controller;
    return Scaffold(
      backgroundColor: Colors.black,
      body: SafeArea(
        child: Column(
          children: [
            // Top bar: flash.
            SizedBox(
              height: 48,
              child: Row(children: [
                if (!_isFront)
                  IconButton(
                    onPressed: _cycleFlash,
                    tooltip: 'Flash',
                    icon: Icon(_flashIcon, color: _flash == FlashMode.off ? Colors.white : Colors.amber),
                  ),
              ]),
            ),
            Expanded(
              child: Stack(children: [
                Positioned.fill(
                  child: _error != null
                      ? _message(_error!)
                      : controller == null || !controller.value.isInitialized
                          ? const Center(child: CircularProgressIndicator(color: Colors.white))
                          : _preview(controller),
                ),
                if (_shutterFlash) const Positioned.fill(child: ColoredBox(color: Colors.black)),
                if (controller != null)
                  Positioned(left: 0, right: 0, bottom: 12, child: _zoomButtons()),
              ]),
            ),
            _controls(),
          ],
        ),
      ),
    );
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _zoomLabelTimer?.cancel();
    _focusRingTimer?.cancel();
    _generation++;
    _controller?.dispose();
    super.dispose();
  }
}
