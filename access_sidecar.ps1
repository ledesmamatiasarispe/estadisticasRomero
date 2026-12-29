# access_sidecar.ps1 — Sidecar 32-bit de lectura directa a Access, generico
# y concurrente. Reemplaza la version anterior (rutas hardcodeadas /query y
# /trabajos, una sola conexion, un pedido a la vez) -- con la app entera
# convirtiendose a este modo, escribir una ruta de PowerShell por cada
# consulta no escala: ahora Python arma el SQL en dialecto Jet/ACE y este
# sidecar solo lo ejecuta (SELECT unicamente) y devuelve filas.
#
# Concurrencia: cada pedido corre en su propio runspace de un pool (Access
# banca bien varios LECTORES al mismo tiempo, el problema clasico es
# escribir, no leer) con su propia conexion -- nunca se comparte una
# OleDbConnection entre threads. Sin esto, con trafico real del sitio cada
# request haria cola detras del anterior.
#
# Sin fallback: si Access no responde, la respuesta es 503 con el error
# real -- main.py no cae a SQLite (pedido explicito del usuario: si no hay
# conexion, la pantalla se queda sin mostrar nada y avisa por que, nunca
# datos viejos silenciosos).
param(
    [string]$DbPath = "\\Laboratorio\m\bases\2011\datos\datosunificado2010.accdb",
    [int]$Port = 8787,
    [int]$MaxConcurrencia = 8,
    [string]$LogPath = "C:\GNC_API\data\access_directo_test.log"
)

$ErrorActionPreference = "Stop"

function Write-Log($msg) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $msg"
    try { Add-Content -Path $LogPath -Value $line -Encoding UTF8 } catch {}
    Write-Host $line
}

$connStr = "Provider=Microsoft.ACE.OLEDB.12.0;Data Source=$DbPath;Persist Security Info=False;"

# Scriptblock que corre UNA request completa dentro de un runspace del pool.
# Nunca toca tablas: el SQL ya viene armado desde Python (access_directo.py),
# esto solo valida que sea un SELECT y lo ejecuta parametrizado.
$workerScript = {
    param($ctx, $connStr, $logPath)

    function Write-LogW($msg) {
        $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $msg"
        try { Add-Content -Path $logPath -Value $line -Encoding UTF8 } catch {}
    }
    function ConvertTo-JsonValueW($val) {
        if ($null -eq $val -or $val -is [DBNull]) { return $null }
        if ($val -is [DateTime]) { return $val.ToString("yyyy-MM-dd HH:mm:ss") }
        return $val
    }

    $req = $ctx.Request
    $resp = $ctx.Response
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $statusCode = 200
    $body = ""
    $path = $req.Url.AbsolutePath
    try {
        if ($path -eq "/ping") {
            $conn = New-Object System.Data.OleDb.OleDbConnection($connStr)
            $conn.Open()
            $body = @{ ok = $true; estado = $conn.State.ToString() } | ConvertTo-Json
            $conn.Close()
        }
        elseif ($path -eq "/sql" -and $req.HttpMethod -eq "POST") {
            $streamReader = New-Object System.IO.StreamReader($req.InputStream, [System.Text.Encoding]::UTF8)
            $raw = $streamReader.ReadToEnd()
            $streamReader.Close()
            $payload = $raw | ConvertFrom-Json
            $sqlTexto = [string]$payload.sql
            if ($sqlTexto.TrimStart() -notmatch '(?i)^select\b') {
                throw "Solo se permiten consultas SELECT"
            }
            $conn = New-Object System.Data.OleDb.OleDbConnection($connStr)
            $conn.Open()
            $cmd = $conn.CreateCommand()
            $cmd.CommandTimeout = 30
            $cmd.CommandText = $sqlTexto
            # OJO: "if ($payload.params)" con un array de un solo elemento
            # colapsa a la verdad de ESE elemento (trampa clasica de
            # PowerShell), no a "el array tiene algo" -- un unico parametro
            # False/0/"" se perdia en silencio y Jet tiraba "falta parametro".
            # Por eso se mide .Count explicitamente, nunca el array como bool.
            $paramList = @($payload.params)
            if ($paramList.Count -gt 0) {
                foreach ($pv in $paramList) {
                    $valor = $pv
                    if ($null -eq $valor) { $valor = [DBNull]::Value }
                    [void]$cmd.Parameters.AddWithValue("?", $valor)
                }
            }
            $rdr = $cmd.ExecuteReader()
            $cols = @(); for ($c = 0; $c -lt $rdr.FieldCount; $c++) { $cols += $rdr.GetName($c) }
            # "$filas += $fila" sobre un array nativo de PowerShell es O(n) por
            # vuelta (copia el array entero) -- O(n^2) total, y con 20-30 mil
            # filas eso eran los 20-45 segundos que tardaban los endpoints de
            # listado. List[object].Add() es O(1) amortizado.
            $filasList = [System.Collections.Generic.List[object]]::new()
            $offset = [int]$payload.offset
            $limite = [int]$payload.limite
            while ($offset -gt 0 -and $rdr.Read()) { $offset-- }
            while (($limite -le 0 -or $filasList.Count -lt $limite) -and $rdr.Read()) {
                $fila = [ordered]@{}
                for ($c = 0; $c -lt $rdr.FieldCount; $c++) { $fila[$cols[$c]] = ConvertTo-JsonValueW $rdr.GetValue($c) }
                $filasList.Add($fila)
            }
            $filas = $filasList.ToArray()
            $rdr.Close()
            $conn.Close()
            $body = @{ ok = $true; filas = $filas; cantidad = $filas.Count } | ConvertTo-Json -Depth 10
            Write-LogW "OK   /sql filas=$($filas.Count) ms=$($sw.ElapsedMilliseconds) sql=$($sqlTexto.Substring(0, [Math]::Min(120, $sqlTexto.Length)))"
        }
        else {
            $statusCode = 404
            $body = @{ ok = $false; error = "ruta desconocida: $path ($($req.HttpMethod))" } | ConvertTo-Json
        }
    } catch {
        $statusCode = 503
        $body = @{ ok = $false; error = $_.ToString() } | ConvertTo-Json
        Write-LogW "ERROR $path -- $_  (ms=$($sw.ElapsedMilliseconds))"
    }
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($body)
    $resp.StatusCode = $statusCode
    $resp.ContentType = "application/json; charset=utf-8"
    $resp.ContentLength64 = $bytes.Length
    $resp.OutputStream.Write($bytes, 0, $bytes.Length)
    $resp.OutputStream.Close()
}

$pool = [System.Management.Automation.Runspaces.RunspaceFactory]::CreateRunspacePool(1, $MaxConcurrencia)
$pool.Open()

$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://127.0.0.1:$Port/")
$listener.Start()
Write-Log "Sidecar arrancado en 127.0.0.1:$Port (Db=$DbPath, concurrencia=$MaxConcurrencia)"

# Pendientes en vuelo -- se limpian (EndInvoke + Dispose) cada vez que el
# accept-loop espera la proxima conexion, para no leakear un PowerShell/
# pipeline por request en un proceso de larga duracion.
$pendientes = New-Object System.Collections.Generic.List[object]
function Limpiar-Pendientes($lista) {
    for ($i = $lista.Count - 1; $i -ge 0; $i--) {
        $item = $lista[$i]
        if ($item.Async.IsCompleted) {
            try { [void]$item.PS.EndInvoke($item.Async) } catch { Write-Log "Worker fallo: $_" }
            $item.PS.Dispose()
            $lista.RemoveAt($i)
        }
    }
}

while ($listener.IsListening) {
    $ctxTask = $listener.GetContextAsync()
    while (-not $ctxTask.Wait(200)) {
        Limpiar-Pendientes $pendientes
    }
    Limpiar-Pendientes $pendientes
    $ctx = $ctxTask.Result
    if ($ctx.Request.Url.AbsolutePath -eq "/health") {
        try {
            $trabado = $false
            foreach ($item in $pendientes) {
                if ($item.Reloj.Elapsed.TotalSeconds -ge 45) {
                    $trabado = $true
                    break
                }
            }
            $body = @{ pid = $PID; trabado = $trabado } | ConvertTo-Json -Compress
            $bytes = [System.Text.Encoding]::UTF8.GetBytes($body)
            $ctx.Response.ContentType = "application/json; charset=utf-8"
            $ctx.Response.ContentLength64 = $bytes.Length
            $ctx.Response.OutputStream.Write($bytes, 0, $bytes.Length)
        } catch [System.Net.HttpListenerException] {
            # La sonda puede haberse desconectado.
        } finally {
            $ctx.Response.Close()
        }
        continue
    }

    $ps = [System.Management.Automation.PowerShell]::Create()
    $ps.RunspacePool = $pool
    [void]$ps.AddScript($workerScript).AddArgument($ctx).AddArgument($connStr).AddArgument($LogPath)
    $async = $ps.BeginInvoke()
    $pendientes.Add(@{ PS = $ps; Async = $async; Reloj = [System.Diagnostics.Stopwatch]::StartNew() })
}
