# Revisar si Wilson es compatible con otro ASUS TUF

Estos pasos solo **leen** información del equipo. No cambian nada y no hace falta ser administrador.

## Antes de empezar

1. En el TUF que quieres revisar, abre el menú Inicio, escribe **PowerShell** y ábrelo (normal, sin "Ejecutar como administrador").
2. Copia cada bloque de abajo, pégalo en PowerShell y pulsa **Enter**.
3. Al terminar, haz el paso 6 para guardar todo en un archivo.

---

## Paso 1: Modelo, BIOS, CPU y GPU

```powershell
Get-CimInstance Win32_ComputerSystemProduct | Select Name, Vendor
Get-CimInstance Win32_BIOS | Select SMBIOSBIOSVersion, ReleaseDate
Get-CimInstance Win32_Processor | Select Name, NumberOfCores
Get-CimInstance Win32_VideoController | Select Name, DriverVersion
```

**Qué apuntar:** el modelo (por ejemplo `FA506NF` o `FX507ZC`). Si empieza por **FA** es AMD; si empieza por **FX**, Intel.

---

## Paso 2: Driver de ASUS

```powershell
Get-Service | Where-Object { $_.Name -match 'asus|atk|armoury' } | Select Name, Status
```

**Qué buscar:** algún servicio de ASUS (por ejemplo "ASUS System Control Interface") con estado `Running`. Si no aparece ninguno, instala **MyASUS** o **Armoury Crate** y vuelve a empezar.

---

## Paso 3: Funciones que tiene el equipo

Copia **todo el bloque de una vez** y pégalo:

```powershell
Add-Type -TypeDefinition @'
using System; using System.Runtime.InteropServices;
public static class Atk {
  [DllImport("kernel32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
  static extern IntPtr CreateFileW(string n, uint a, uint s, IntPtr sa, uint c, uint f, IntPtr t);
  [DllImport("kernel32.dll", SetLastError=true)]
  static extern bool DeviceIoControl(IntPtr h, uint code, byte[] i, int il, byte[] o, int ol, out int r, IntPtr ov);
  static IntPtr h = IntPtr.Zero;
  public static long Dsts(uint dev) {
    if (h == IntPtr.Zero) { h = CreateFileW(@"\\.\ATKACPI", 0xC0000000, 3, IntPtr.Zero, 3, 0x80, IntPtr.Zero);
      if (h == new IntPtr(-1)) throw new Exception("No abre ATKACPI, error " + Marshal.GetLastWin32Error()); }
    byte[] inb = new byte[16];
    BitConverter.GetBytes(0x53545344u).CopyTo(inb, 0); BitConverter.GetBytes(8u).CopyTo(inb, 4);
    BitConverter.GetBytes(dev).CopyTo(inb, 8);
    byte[] o = new byte[32]; int r;
    if (!DeviceIoControl(h, 0x0022240C, inb, 16, o, 32, out r, IntPtr.Zero)) return -1;
    return BitConverter.ToUInt32(o, 0);
  }
}
'@
$ids = [ordered]@{
 'Fan CPU RPM'=0x00110013; 'Fan GPU RPM'=0x00110014; 'Modo termico'=0x00120075; 'Modo termico (alt)'=0x00110019
 'Curva CPU'=0x00110024; 'Curva GPU'=0x00110025; 'GPU Eco'=0x00090020; 'MUX'=0x00090016
 'PPT SPL'=0x001200A0; 'PPT sPPT'=0x001200A3; 'PPT fPPT'=0x001200C1
 'RGB TUF'=0x00100056; 'Brillo teclado'=0x00050021; 'Limite bateria'=0x00120057
}
$atk = foreach ($k in $ids.Keys) {
  $v = [Atk]::Dsts([uint32]$ids[$k])
  $ok = if ($v -le 0 -or $v -eq 0xFFFFFFFE) { 'NO' } else { 'SI' }
  '{0,-20} 0x{1:X8} -> 0x{2:X8}  {3}' -f $k, $ids[$k], $v, $ok
}
$atk
```

**Cómo leer el resultado:**

| Ves | Significa |
|---|---|
| `SI` | El equipo tiene esa función. |
| `NO`, `0x00000000` o `0xFFFFFFFE` | No la tiene. |
| Error "No abre ATKACPI" | Falta el driver de ASUS (vuelve al paso 2). |

- **Fan RPM:** los últimos 4 dígitos hexadecimales × 100 son las RPM.
- **PPT (SPL, sPPT, fPPT):** sale `NO` aunque funcione, porque esos IDs solo aceptan escritura. **No intentes escribir valores de potencia**: los vatios dependen de cada CPU.

---

## Paso 4: GPU NVIDIA

Solo si el paso 1 mostró una tarjeta NVIDIA:

```powershell
nvidia-smi --query-gpu=name,power.limit,temperature.gpu --format=csv
```

Si dice que no reconoce `nvidia-smi`, instala o actualiza el driver de NVIDIA.

---

## Paso 5: Guardar todo en un archivo

Ejecútalo en la **misma ventana** de PowerShell donde hiciste el paso 3:

```powershell
& {
  Get-CimInstance Win32_ComputerSystemProduct | Select Name, Vendor
  Get-CimInstance Win32_BIOS | Select SMBIOSBIOSVersion, ReleaseDate
  Get-CimInstance Win32_Processor | Select Name, NumberOfCores
  Get-CimInstance Win32_VideoController | Select Name, DriverVersion
  Get-Service | Where-Object { $_.Name -match 'asus|atk|armoury' } | Select Name, Status
  $atk
  try { nvidia-smi --query-gpu=name,power.limit,temperature.gpu --format=csv } catch { 'sin nvidia-smi' }
} | Out-File "$env:USERPROFILE\Desktop\tuf_info.txt"
```

Esto crea **`tuf_info.txt` en el Escritorio**.

---

## Paso 6: Enviar el resultado

Envía `tuf_info.txt` para ajustar Wilson a ese modelo.

## Si algo falla

- **PowerShell bloquea `Add-Type`:** el antivirus puede estar frenándolo. Desactívalo un momento o prueba en otra ventana.
- **El paso 3 da error rojo en `Add-Type` al pegarlo dos veces:** cierra PowerShell, abre uno nuevo y empieza desde el paso 3.
