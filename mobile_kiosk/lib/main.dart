import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:webview_flutter/webview_flutter.dart';

const String _defaultUrl = 'http://192.168.0.116:50504/';
const String _prefsUrlKey = 'gnc_kiosk_url';

void main() {
  runApp(const KioskApp());
}

class KioskApp extends StatelessWidget {
  const KioskApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'GNC API',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: const Color(0xFF4FC3F7)),
        scaffoldBackgroundColor: const Color(0xFF0D1117),
      ),
      home: const KioskScreen(),
    );
  }
}

class KioskScreen extends StatefulWidget {
  const KioskScreen({super.key});

  @override
  State<KioskScreen> createState() => _KioskScreenState();
}

class _KioskScreenState extends State<KioskScreen> with WidgetsBindingObserver {
  late final WebViewController _controller;
  String _url = _defaultUrl;
  bool _loading = true;
  String? _error;

  // Gesto oculto para entrar a "Opciones de kiosco" sin que un uso normal lo
  // dispare por accidente: 5 toques en la esquina superior derecha (una
  // franja invisible de 70x70, fuera del contenido real de la app) en menos
  // de 3 segundos.
  int _tapCount = 0;
  DateTime? _firstTapAt;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _setImmersive();
    _cargarUrlGuardadaYarrancar();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  // Al volver de background (otra app, o el usuario destapó la barra del
  // sistema) se re-aplica el modo inmersivo -- Android a veces lo revierte
  // solo al reanudar.
  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) _setImmersive();
  }

  void _setImmersive() {
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky);
    SystemChrome.setPreferredOrientations(const []); // sin restricción -- tablet horizontal o vertical
  }

  Future<void> _cargarUrlGuardadaYarrancar() async {
    final prefs = await SharedPreferences.getInstance();
    final guardada = prefs.getString(_prefsUrlKey);
    if (guardada != null && guardada.trim().isNotEmpty) _url = guardada.trim();
    _iniciarWebView();
  }

  void _iniciarWebView() {
    _controller = WebViewController()
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..setBackgroundColor(const Color(0xFF0D1117))
      ..setNavigationDelegate(NavigationDelegate(
        onPageStarted: (_) => setState(() { _loading = true; _error = null; }),
        onPageFinished: (_) => setState(() => _loading = false),
        onWebResourceError: (err) {
          // mainFrame-only: un recurso suelto (ej. una imagen rota) no tiene
          // que tirar abajo toda la pantalla de "sin conexión".
          if (err.isForMainFrame ?? true) {
            setState(() {
              _loading = false;
              _error = 'No se pudo conectar con ${_url}\n\n${err.description}';
            });
          }
        },
      ))
      ..loadRequest(Uri.parse(_url));
    setState(() {});
  }

  void _reintentar() {
    setState(() { _loading = true; _error = null; });
    _controller.loadRequest(Uri.parse(_url));
  }

  void _onEsquinaTap() {
    final ahora = DateTime.now();
    if (_firstTapAt == null || ahora.difference(_firstTapAt!) > const Duration(seconds: 3)) {
      _firstTapAt = ahora;
      _tapCount = 1;
    } else {
      _tapCount++;
    }
    if (_tapCount >= 5) {
      _tapCount = 0;
      _firstTapAt = null;
      _abrirOpcionesKiosco();
    }
  }

  Future<void> _abrirOpcionesKiosco() async {
    final campo = TextEditingController(text: _url);
    final accion = await showDialog<String>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Opciones de kiosco'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Text('Dirección del servidor GNC API:', style: TextStyle(fontSize: 12)),
            const SizedBox(height: 6),
            TextField(
              controller: campo,
              keyboardType: TextInputType.url,
              decoration: const InputDecoration(border: OutlineInputBorder(), hintText: 'http://192.168.0.116:50504/'),
            ),
          ],
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, 'salir'), child: const Text('Salir de la app')),
          TextButton(onPressed: () => Navigator.pop(ctx, 'cancelar'), child: const Text('Cancelar')),
          FilledButton(onPressed: () => Navigator.pop(ctx, 'guardar'), child: const Text('Guardar')),
        ],
      ),
    );
    if (accion == 'guardar') {
      final nueva = campo.text.trim();
      if (nueva.isNotEmpty && nueva != _url) {
        _url = nueva;
        final prefs = await SharedPreferences.getInstance();
        await prefs.setString(_prefsUrlKey, _url);
        _reintentar();
      }
    } else if (accion == 'salir') {
      SystemNavigator.pop();
    }
  }

  @override
  Widget build(BuildContext context) {
    return PopScope(
      // Nunca se sale de la app con el botón atrás de Android -- es un
      // kiosco, no un navegador. Dentro de la app SI se puede volver de
      // página (atrás navega el WebView), solo no se abandona la app.
      canPop: false,
      onPopInvokedWithResult: (didPop, result) async {
        if (await _controller.canGoBack()) _controller.goBack();
      },
      child: Scaffold(
        backgroundColor: const Color(0xFF0D1117),
        body: Stack(
          children: [
            if (_error == null) WebViewWidget(controller: _controller),
            if (_loading)
              const Center(child: CircularProgressIndicator(color: Color(0xFF4FC3F7))),
            if (_error != null)
              Center(
                child: Padding(
                  padding: const EdgeInsets.all(24),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      const Icon(Icons.wifi_off, color: Color(0xFF8B949E), size: 48),
                      const SizedBox(height: 12),
                      Text(_error!, textAlign: TextAlign.center, style: const TextStyle(color: Color(0xFF8B949E))),
                      const SizedBox(height: 20),
                      FilledButton(onPressed: _reintentar, child: const Text('Reintentar')),
                    ],
                  ),
                ),
              ),
            // Franja invisible para el gesto de 5 toques -- no se dibuja nada
            // encima del contenido real.
            Positioned(
              top: 0,
              right: 0,
              width: 70,
              height: 70,
              child: GestureDetector(
                behavior: HitTestBehavior.translucent,
                onTap: _onEsquinaTap,
              ),
            ),
          ],
        ),
      ),
    );
  }
}
