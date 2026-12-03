import 'dart:async';
import 'dart:io';
import 'dart:math';
import 'dart:ui' as ui;
import 'package:cached_network_image/cached_network_image.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:image_picker/image_picker.dart';
import 'package:photo_manager/photo_manager.dart';
import 'package:amplify_flutter/amplify_flutter.dart';
import 'package:uuid/uuid.dart';
import 'package:cloud_lens/Pages/check_page.dart';
import 'package:cloud_lens/Pages/editing_page.dart';
import 'package:cloud_lens/database.dart'; // For DBHelper.insertFavorite

/// A photo in the user's cloud library: its S3 path and a signed link to it.
/// Signed links change every time they are made, so the path is the cache key.
class CloudPhoto {
  final String path;
  final String url;

  const CloudPhoto(this.path, this.url);
}

class PhotosPage extends StatefulWidget {
  const PhotosPage({super.key});

  @override
  State<PhotosPage> createState() => _PhotosPageState();
}

class _PhotosPageState extends State<PhotosPage> with SingleTickerProviderStateMixin, WidgetsBindingObserver {
  final _picker = ImagePicker();
  File? _selectedImage;
  List<CloudPhoto> _cloudPhotos = [];
  bool _cloudLoading = true;

  // Every photo on the phone, newest first, read through the system photo
  // library so the Local tab works on both iOS and Android. Photos are read a
  // page at a time as the user scrolls, so libraries of any size open quickly.
  static const _pageSize = 120;
  // iOS lists the library oldest first unless told otherwise. The creation-time
  // filter is turned off: by default it only lets through photos taken before
  // the moment this filter was made, so photos taken later (with the Camera
  // tab or any other app) stayed hidden until the app was restarted.
  static final _newestFirst = FilterOptionGroup(
    createTimeCond: DateTimeCond.def().copyWith(ignore: true),
    orders: [const OrderOption(type: OrderOptionType.createDate, asc: false)],
  );
  AssetPathEntity? _library;
  List<AssetEntity> _localPhotos = [];
  int _localTotal = 0;
  bool _localLoading = true;
  bool _loadingMore = false;
  bool _localAccess = true;
  bool _limitedAccess = false; // iOS "Selected Photos" or Android "Allow limited access"
  int _loadGeneration = 0; // a newer reload makes older, still-running ones stop
  Timer? _changeDebounce;

  // Recently shown thumbnails, so scrolling back is instant without keeping
  // every thumbnail of a large library in memory.
  static const _thumbnailCacheSize = 600;
  final _thumbnails = <String, Future<Uint8List?>>{}; // keeps insertion order

  late TabController _tabController;

  @override
  void initState() {
    super.initState();
    _tabController = TabController(length: 2, vsync: this);
    WidgetsBinding.instance.addObserver(this);
    // Photos taken, saved or deleted in other apps, or a change to the photo
    // permission, show up without the user having to pull to refresh.
    PhotoManager.addChangeCallback(_onLibraryChanged);
    _fetchCloudImages();
    _loadLocalPhotos().then((_) => PhotoManager.startChangeNotify());
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // The user may have changed the photo permission in Settings.
    if (state == AppLifecycleState.resumed) _loadLocalPhotos();
  }

  void _onLibraryChanged(MethodCall call) {
    _changeDebounce?.cancel();
    _changeDebounce = Timer(const Duration(milliseconds: 500), _loadLocalPhotos);
  }

  /// Reads the first page of the library again, newest first.
  Future<void> _loadLocalPhotos() async {
    final generation = ++_loadGeneration;
    try {
      final permission = await PhotoManager.requestPermissionExtend(
        requestOption: const PermissionRequestOption(androidPermission: AndroidPermission(
          type: RequestType.image, mediaLocation: false)),
      );
      if (generation != _loadGeneration || !mounted) return;
      if (!permission.hasAccess) {
        setState(() {
          _localAccess = false;
          _localLoading = false;
          _localPhotos = [];
        });
        return;
      }
      final albums = await PhotoManager.getAssetPathList(
          onlyAll: true, type: RequestType.image, filterOption: _newestFirst);
      final library = albums.isEmpty ? null : albums.first;
      final total = library == null ? 0 : await library.assetCountAsync;
      final first = library == null || total == 0
          ? <AssetEntity>[]
          : await library.getAssetListPaged(page: 0, size: _pageSize);
      if (generation != _loadGeneration || !mounted) return;
      setState(() {
        _localAccess = true;
        _limitedAccess = permission == PermissionState.limited;
        _library = library;
        _localTotal = total;
        _localPhotos = first;
        _localLoading = false;
      });
    } catch (e) {
      debugPrint("Error reading local photos: $e");
      if (generation == _loadGeneration && mounted) setState(() => _localLoading = false);
    }
  }

  /// Reads the next page when the user scrolls near the end of the loaded photos.
  Future<void> _loadMoreLocalPhotos() async {
    final library = _library;
    if (_loadingMore || library == null || _localPhotos.length >= _localTotal) return;
    _loadingMore = true;
    final generation = _loadGeneration;
    try {
      final next = await library.getAssetListPaged(page: _localPhotos.length ~/ _pageSize, size: _pageSize);
      if (generation != _loadGeneration || !mounted) return;
      final shown = _localPhotos.map((p) => p.id).toSet();
      setState(() => _localPhotos = [..._localPhotos, ...next.where((p) => !shown.contains(p.id))]);
    } catch (e) {
      debugPrint("Error reading more local photos: $e");
    } finally {
      _loadingMore = false;
    }
  }

  Future<Uint8List?> _thumbnail(AssetEntity photo) {
    final cached = _thumbnails.remove(photo.id);
    final thumbnail = cached ?? photo.thumbnailDataWithSize(const ThumbnailSize.square(300));
    _thumbnails[photo.id] = thumbnail; // most recently used last
    while (_thumbnails.length > _thumbnailCacheSize) {
      _thumbnails.remove(_thumbnails.keys.first);
    }
    return thumbnail;
  }

  Future<void> _openLocalPhoto(AssetEntity photo) async {
    // On iOS this is a JPEG copy of the photo, downloaded from iCloud if needed.
    final file = await photo.file;
    if (!mounted) return;
    if (file == null) {
      _showMessage("This photo couldn't be opened.");
      return;
    }
    showDialog(context: context, builder: (context) => _buildLocalImageDialog(file, photo: photo));
  }

  /// Opens the editor, then refreshes both tabs once the user comes back,
  /// since the editor can save images to the gallery.
  Future<void> _openEditor(String imageUrl) async {
    await Navigator.push(
      context,
      MaterialPageRoute(builder: (context) => EditingImages(imageUrl: imageUrl)),
    );
    if (!mounted) return;
    await _loadLocalPhotos();
    await _fetchCloudImages();
  }

  Future<void> _pickImage() async {
    final pickedFile = await _picker.pickImage(source: ImageSource.gallery);
    if (pickedFile != null) {
      final imageFile = File(pickedFile.path);
      if (!mounted) return;
      setState(() {
        _selectedImage = imageFile;
      });

      showDialog(
        context: context,
        builder: (context) => _buildLocalImageDialog(imageFile),
      );
    }
  }

  void _showMessage(String message) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(message)));
  }

  /// Uploads the selected image to S3 and returns its key, or null if it failed.
  Future<String?> _uploadSelected() async {
    if (_selectedImage == null) return null;

    try {
      final user = await Amplify.Auth.getCurrentUser();
      final userID = user.userId;
      final photoID = Uuid().v4();
      final (bytes, contentType, extension) = await _uploadable(await _selectedImage!.readAsBytes());
      final fileName = '${userID}_$photoID.$extension';

      // Upload straight to the configured S3 bucket using the signed-in
      // user's Cognito identity pool credentials.
      await Amplify.Storage.uploadData(
        data: StorageDataPayload.bytes(bytes, contentType: contentType),
        path: StoragePath.fromString(fileName),
      ).result;
      return fileName;
    } on StorageException catch (e) {
      debugPrint("Error uploading image: ${e.message}");
      _showMessage('Upload failed: ${e.message}');
    } catch (e) {
      debugPrint("Error uploading image: $e");
      _showMessage('Upload failed: $e');
    }
    return null;
  }

  /// The image as JPEG or PNG, the formats the credibility check can read.
  /// Anything else, such as an iPhone's HEIC photo, becomes a PNG at most
  /// 2048 pixels wide, which keeps it under Textract's 10 MB limit.
  Future<(Uint8List, String, String)> _uploadable(Uint8List bytes) async {
    if (bytes.length > 3 && bytes[0] == 0xFF && bytes[1] == 0xD8) return (bytes, 'image/jpeg', 'jpg');
    if (bytes.length > 3 && bytes[0] == 0x89 && bytes[1] == 0x50 && bytes[2] == 0x4E && bytes[3] == 0x47) {
      return (bytes, 'image/png', 'png');
    }
    final descriptor = await ui.ImageDescriptor.encoded(await ui.ImmutableBuffer.fromUint8List(bytes));
    final codec = await descriptor.instantiateCodec(targetWidth: min(descriptor.width, 2048));
    final frame = await codec.getNextFrame();
    final png = await frame.image.toByteData(format: ui.ImageByteFormat.png);
    return (png!.buffer.asUint8List(), 'image/png', 'png');
  }

  Future<void> _uploadAndEdit() async {
    final key = await _uploadSelected();
    if (key == null || !mounted) return;
    final cloudImageURL = await _fetchCloudImageURL(key);
    if (!mounted) return;
    await _openEditor(cloudImageURL);
  }

  /// Uploads the selected image and starts a credibility check on it (FR 1.4).
  Future<void> _uploadAndCheck() async {
    final key = await _uploadSelected();
    if (key == null || !mounted) return;
    await Navigator.push(
      context,
      MaterialPageRoute(builder: (context) => CheckPage(imageKey: key)),
    );
    if (!mounted) return;
    await _fetchCloudImages();
  }

  /// Deletes a photo from the phone after the user confirms; the system asks once more.
  Future<void> _deleteLocalPhoto(AssetEntity photo) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Delete photo?'),
        content: const Text('This deletes the photo from your phone. It cannot be undone.'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context, false), child: const Text('Cancel')),
          TextButton(
            onPressed: () => Navigator.pop(context, true),
            child: const Text('Delete', style: TextStyle(color: Colors.red)),
          ),
        ],
      ),
    );
    if (confirmed != true || !mounted) return;
    try {
      final deleted = await PhotoManager.editor.deleteWithIds([photo.id]);
      if (!mounted || !deleted.contains(photo.id)) return; // cancelled in the system dialog
      Navigator.pop(context); // close the photo dialog
      setState(() {
        _localPhotos = _localPhotos.where((p) => p.id != photo.id).toList();
        _localTotal = max(0, _localTotal - 1);
      });
      _showMessage('Photo deleted');
    } catch (e) {
      debugPrint("Error deleting local photo: $e");
      _showMessage("This photo couldn't be deleted.");
    }
  }

  Future<String> _fetchCloudImageURL(String fileName) async {
    try {
      final urlResult = await Amplify.Storage.getUrl(path: StoragePath.fromString(fileName)).result;
      return urlResult.url.toString();
    } catch (e) {
      debugPrint("Error fetching cloud image URL: $e");
      return "";
    }
  }

  Future<void> _fetchCloudImages() async {
    try {
      final user = await Amplify.Auth.getCurrentUser();
      final userID = user.userId;

      final operation = Amplify.Storage.list(path: StoragePath.fromString(userID));
      final result = await operation.result;

      final filteredFiles = result.items
          .where((item) => item.path.startsWith(userID))
          .toList();
      // Newest first, so the latest upload is at the top of the grid.
      final epoch = DateTime.fromMillisecondsSinceEpoch(0);
      filteredFiles.sort((a, b) => (b.lastModified ?? epoch).compareTo(a.lastModified ?? epoch));

      // Sign every link at once instead of one after another.
      final photos = await Future.wait(filteredFiles.map((file) async {
        final urlResult = await Amplify.Storage.getUrl(path: StoragePath.fromString(file.path)).result;
        return CloudPhoto(file.path, urlResult.url.toString());
      }));

      if (!mounted) return;
      setState(() => _cloudPhotos = photos);
    } catch (e) {
      debugPrint("Error fetching cloud images: $e");
    } finally {
      if (mounted) setState(() => _cloudLoading = false);
    }
  }

  Future<void> _deleteCloudImage(CloudPhoto photo) async {
    try {
      await Amplify.Storage.remove(path: StoragePath.fromString(photo.path)).result;
      if (!mounted) return;
      setState(() {
        _cloudPhotos.remove(photo);
      });
    } catch (e) {
      debugPrint("Error deleting image: $e");
    }
  }

  Future<void> _saveToFavorites(String url) async {
    if (url.isNotEmpty) {
      try {
        await DBHelper.insertFavorite(url);
        if (!mounted) return;
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text("Added to Favorites")),
        );
      } catch (e) {
        debugPrint("Error saving to favorites: $e");
      }
    }
  }

  /// [photo] is set for photos in the Local tab, which can be deleted; a photo
  /// picked from the gallery is a temporary copy, so deleting it would mean nothing.
  AlertDialog _buildLocalImageDialog(File imageFile, {AssetEntity? photo}) {
    void upload(Future<void> Function() then) {
      setState(() {
        _selectedImage = imageFile;
      });
      Navigator.pop(context);
      then();
    }

    // Listing the buttons directly lets the dialog wrap them on narrow screens.
    return AlertDialog(
      content: Image.file(imageFile, fit: BoxFit.cover),
      actions: [
        if (photo != null)
          TextButton(
            onPressed: () => _deleteLocalPhoto(photo),
            child: const Text('Delete', style: TextStyle(color: Colors.red)),
          ),
        TextButton(
          onPressed: () => upload(_uploadAndCheck),
          child: const Text('Upload and Check'),
        ),
        TextButton(
          onPressed: () => upload(_uploadAndEdit),
          child: const Text('Upload and Edit'),
        ),
      ],
    );
  }

  /// Opens a credibility check for a cloud photo (FR 1.4).
  Future<void> _openCheck(CloudPhoto photo) async {
    Navigator.pop(context); // close the photo dialog
    await Navigator.push(
      context,
      MaterialPageRoute(builder: (context) => CheckPage(imageKey: photo.path)),
    );
  }

  /// A cloud photo, from the phone's cache after the first download. Grid
  /// tiles use a small copy ([thumbnail]) so the grid fills in quickly.
  Widget _cloudImage(CloudPhoto photo, {bool thumbnail = false}) {
    return CachedNetworkImage(
      imageUrl: photo.url,
      cacheKey: thumbnail ? 'thumb:${photo.path}' : photo.path,
      maxWidthDiskCache: thumbnail ? 400 : null,
      memCacheWidth: thumbnail ? 300 : null,
      fit: BoxFit.cover,
      fadeInDuration: const Duration(milliseconds: 150),
      placeholder: (context, url) => Container(color: Colors.white24),
      errorWidget: (context, url, error) => const Icon(Icons.broken_image_outlined),
    );
  }

  AlertDialog _buildCloudImageDialog(CloudPhoto photo) {
    // Listing the buttons directly lets the dialog wrap them on narrow screens.
    return AlertDialog(
      content: _cloudImage(photo),
      actions: [
        TextButton(
          onPressed: () async => await _saveToFavorites(photo.url),
          child: const Text('Favorite'),
        ),
        TextButton(
          onPressed: () => _openCheck(photo),
          child: const Text('Check'),
        ),
        TextButton(
          onPressed: () => _openEditor(photo.url),
          child: const Text('Edit'),
        ),
        TextButton(
          onPressed: () async {
            await _deleteCloudImage(photo);
            if (!mounted) return;
            Navigator.pop(context);
          },
          child: const Text('Delete'),
        ),
      ],
    );
  }

  /// Shown when the user let CloudLens see only some of their photos.
  Widget _limitedAccessBanner() {
    return Card(
      margin: const EdgeInsets.fromLTRB(8, 8, 8, 0),
      child: Padding(
        padding: const EdgeInsets.fromLTRB(12, 8, 4, 4),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          const Text('CloudLens can see only the photos you selected.'),
          Wrap(alignment: WrapAlignment.end, children: [
            if (Platform.isIOS)
              TextButton(
                onPressed: () async {
                  await PhotoManager.presentLimited(type: RequestType.image);
                  await _loadLocalPhotos();
                },
                child: const Text('Select more'),
              ),
            TextButton(onPressed: PhotoManager.openSetting, child: const Text('Allow all photos')),
          ]),
        ]),
      ),
    );
  }

  Widget _localTab() {
    if (_localLoading && _localPhotos.isEmpty) {
      return const Center(child: CircularProgressIndicator());
    }
    if (!_localAccess) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(mainAxisSize: MainAxisSize.min, children: [
            const Text('CloudLens needs access to your photos to show them here.', textAlign: TextAlign.center),
            const SizedBox(height: 12),
            ElevatedButton(onPressed: PhotoManager.openSetting, child: const Text('Open Settings')),
          ]),
        ),
      );
    }
    final grid = RefreshIndicator(
      onRefresh: _loadLocalPhotos,
      child: _localPhotos.isEmpty
          ? ListView(children: const [
              SizedBox(height: 200),
              Center(child: Text("No local images available.")),
            ])
          : GridView.builder(
              padding: const EdgeInsets.all(8.0),
              gridDelegate: const SliverGridDelegateWithFixedCrossAxisCount(
                crossAxisCount: 3,
                crossAxisSpacing: 8.0,
                mainAxisSpacing: 8.0,
              ),
              itemCount: _localPhotos.length,
              itemBuilder: (context, index) {
                if (index >= _localPhotos.length - 30) _loadMoreLocalPhotos();
                final photo = _localPhotos[index];
                return GestureDetector(
                  key: ValueKey(photo.id),
                  onTap: () => _openLocalPhoto(photo),
                  child: FutureBuilder<Uint8List?>(
                    future: _thumbnail(photo),
                    builder: (context, snapshot) => snapshot.data == null
                        ? Container(color: Colors.white24)
                        : Image.memory(snapshot.data!, fit: BoxFit.cover, gaplessPlayback: true),
                  ),
                );
              },
            ),
    );
    if (!_limitedAccess) return grid;
    return Column(children: [_limitedAccessBanner(), Expanded(child: grid)]);
  }

  Widget _cloudTab() {
    if (_cloudLoading && _cloudPhotos.isEmpty) {
      return const Center(child: CircularProgressIndicator());
    }
    // Pull down to refresh; the empty state scrolls too so the gesture works there.
    return RefreshIndicator(
      onRefresh: _fetchCloudImages,
      child: _cloudPhotos.isEmpty
          ? ListView(children: const [
              SizedBox(height: 200),
              Center(child: Text("No cloud images available.")),
            ])
          : GridView.builder(
              padding: const EdgeInsets.all(8.0),
              gridDelegate: const SliverGridDelegateWithFixedCrossAxisCount(
                crossAxisCount: 3,
                crossAxisSpacing: 8.0,
                mainAxisSpacing: 8.0,
              ),
              itemCount: _cloudPhotos.length,
              itemBuilder: (context, index) {
                final photo = _cloudPhotos[index];
                return GestureDetector(
                  key: ValueKey(photo.path),
                  onTap: () {
                    showDialog(
                      context: context,
                      builder: (context) => _buildCloudImageDialog(photo),
                    );
                  },
                  child: _cloudImage(photo, thumbnail: true),
                );
              },
            ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        toolbarHeight: 0,
        bottom: TabBar(
          controller: _tabController,
          tabs: const [Tab(text: "Local"), Tab(text: "Cloud")],
        ),
      ),
      body: Stack(
        children: [
          Container(
            decoration: const BoxDecoration(
              gradient: LinearGradient(
                begin: Alignment.topCenter,
                end: Alignment.bottomCenter,
                colors: [Color(0xFF8EC5FC), Color(0xFFE0C3FC)],
              ),
            ),
          ),
          TabBarView(
            controller: _tabController,
            children: [
              _localTab(),
              _cloudTab(),
            ],
          ),
        ],
      ),
      floatingActionButton: FloatingActionButton(
        onPressed: _pickImage,
        tooltip: 'Select Image',
        child: const Icon(Icons.add_a_photo),
      ),
    );
  }

  @override
  void dispose() {
    _changeDebounce?.cancel();
    PhotoManager.removeChangeCallback(_onLibraryChanged);
    PhotoManager.stopChangeNotify();
    WidgetsBinding.instance.removeObserver(this);
    _tabController.dispose();
    super.dispose();
  }
}
