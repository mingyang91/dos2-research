#include <metal_stdlib>
using namespace metal;

// The names and types here are the AIR-generated varying ABI. Only PositionVS
// is a system value; the other fields remain implicit generated varyings.
struct VolumeFragmentInput {
    float4 PositionVS [[position]];
    float4 PositionWS;
    float3 LightPositionVS;
    float3 LightPositionWS;
    float3 LightDirectionVS;
    float4 TexCoords;
};

struct PerView {
    float4x4 global_View;
    float4x4 global_Projection;
    float4x4 global_ViewProjection;
    float4 global_ViewPos;
    float4 global_ViewInfo;
    float4 global_ScaleAndBias;
};

// Float3 uniforms occupy 16-byte slots. Point transforms explicitly use w=1.
struct LocalUniformsPS {
    float4x4 ProjectionMatrix;
    float4x4 LightWorldMatrix;
    float4x4 LightViewMatrix;
    float4x4 LightProjectionMatrix;
    float4x4 LightProjectionMatrixInv;
    float3 LightColor;
    float4 LightProperties;
    float LightIntensity;
    float VolumetricLightIntensity;
    float VolumetricLightCollisionProbability;
    float VolumetricNumSamples;
    float VolumetricNumSamplesRcp;
    float3 CameraWorldPosition;
    float4 VPtoRTScaleBias;
};

struct LocalUniformsPSScreenSpace {
    float4x4 ProjectionMatrix;
    float4x4 LightWorldMatrix;
    float4x4 LightViewMatrix;
    float4x4 LightProjectionMatrix;
    float4x4 LightProjectionMatrixInv;
    float4x4 ViewMatrix;
    float4x4 LightViewWorldMatrixInv;
    float3 LightColor;
    float4 LightProperties;
    float LightIntensity;
    float VolumetricLightIntensity;
    float VolumetricLightCollisionProbability;
    float VolumetricNumSamples;
    float VolumetricNumSamplesRcp;
    float3 CameraWorldPosition;
    float4 VPtoRTScaleBias;
};

constant float RandIndices[64] = {
    23.0f, 14.0f, 45.0f, 21.0f, 10.0f, 12.0f, 18.0f, 57.0f,
    50.0f, 37.0f,  3.0f, 29.0f,  9.0f, 53.0f,  8.0f, 34.0f,
    55.0f, 41.0f, 54.0f, 60.0f, 16.0f, 40.0f, 25.0f,  4.0f,
    43.0f, 20.0f, 52.0f, 32.0f, 51.0f,  1.0f, 42.0f, 56.0f,
    49.0f, 11.0f, 62.0f, 46.0f, 44.0f,  2.0f, 19.0f, 17.0f,
    22.0f, 39.0f, 61.0f, 15.0f,  6.0f, 33.0f, 24.0f, 36.0f,
    48.0f, 47.0f, 58.0f, 28.0f, 38.0f, 59.0f, 30.0f,  0.0f,
    26.0f, 13.0f, 35.0f, 31.0f,  5.0f, 63.0f, 27.0f,  7.0f
};


inline float2 ConvertTexCoordsVPtoRT(float2 uv, float4 scaleBias) {
    return scaleBias.xy * uv + scaleBias.zw;
}

inline float3 NormalizeBySqrt(float3 value) {
    return value / sqrt(dot(value, value));
}

inline float3 NormalizeByRsqrt(float3 value) {
    return value * rsqrt(dot(value, value));
}

inline float FloatFromBits(uint bits) {
    return as_type<float>(bits);
}

// Preserve every valid original lookup; wrap only out-of-range indices.
inline uint GetRandIndex(float2 positionVS) {
    float2 q = fmod(fmod(positionVS, float2(8.0f)) +
                    1.25f * positionVS, float2(8.0f));
    int originalIndex = int(q.y * 8.0f + q.x);
    return uint(originalIndex) & 63u;
}

struct NoVolumeTexture {};
struct LightSpaceVolumeTexture {};
struct ScreenSpaceVolumeTexture {};

// The non-textured entry point has no LightVolumeTexture binding. Its mode
// contributes unity; the other two modes keep their original integer reads.
template<typename Uniforms>
inline float3 ReadVolumeTexture(NoVolumeTexture,
                                constant Uniforms&,
                                texture2d<float>,
                                float2,
                                float3,
                                uint2) {
    return float3(1.0f);
}

template<typename Uniforms>
inline float3 ReadVolumeTexture(LightSpaceVolumeTexture,
                                constant Uniforms&,
                                texture2d<float> volumeTexture,
                                float2 projectedUV,
                                float3,
                                uint2) {
    uint2 texel = uint2(projectedUV * float2(volumeTexture.get_width(0),
                                             volumeTexture.get_height(0)));
    return volumeTexture.read(texel, 0).rgb;
}

inline float3 ReadVolumeTexture(ScreenSpaceVolumeTexture,
                                constant LocalUniformsPSScreenSpace& uniforms,
                                texture2d<float> volumeTexture,
                                float2,
                                float3 samplePosition,
                                uint2) {
    float4 samplePoint = float4(samplePosition, 1.0f);
    samplePoint = uniforms.LightViewWorldMatrixInv * samplePoint;
    samplePoint = uniforms.ViewMatrix * samplePoint;
    samplePoint = uniforms.ProjectionMatrix * samplePoint;
    samplePoint /= samplePoint.w;
    samplePoint = samplePoint * 0.5f + float4(0.5f, 0.5f, 0.0f, 0.0f);
    float2 uv = samplePoint.xy;
    uint2 texel = uint2(uv * float2(volumeTexture.get_width(0),
                                    volumeTexture.get_height(0)));
    return volumeTexture.read(texel, 0).rgb;
}

template<typename Uniforms, typename VolumeMode>
inline float4 EvaluateLightVolume(
    VolumeFragmentInput in,
    constant PerView& perView,
    constant Uniforms& uniforms,
    texture2d<float> exposureTexture,
    sampler pointSampler,
    depth2d<float> pointLightShadowDepth,
    texture2d<float> lightVolumeTexture,
    texture2d<float> linearDepthTexture,
    VolumeMode volumeMode) {
    // AIR converts the TexCoords varying to top-left UV, applies VP-to-RT
    // scale/bias, then reads the maximum of a 2x2 block at an even texel.
    float2 depthUV = in.TexCoords.xy / in.TexCoords.w;
    depthUV = depthUV * 0.5f + 0.5f;
    depthUV.y = 1.0f - depthUV.y;
    depthUV = ConvertTexCoordsVPtoRT(depthUV, uniforms.VPtoRTScaleBias);

    uint2 depthSize = uint2(linearDepthTexture.get_width(0),
                            linearDepthTexture.get_height(0));
    uint2 depthTexel = uint2(depthUV * float2(depthSize));
    uint2 evenTexel = uint2(float2(depthTexel) * 0.5f) * 2u;
    float d00 = linearDepthTexture.read(evenTexel, 0).r;
    float d10 = linearDepthTexture.read(evenTexel + uint2(1u, 0u), 0).r;
    float d11 = linearDepthTexture.read(evenTexel + uint2(1u, 1u), 0).r;
    float d01 = linearDepthTexture.read(evenTexel + uint2(0u, 1u), 0).r;
    float maxDepth = max(d00, max(d10, max(d11, d01)));

    // AIR takes the z component from global_ViewInfo.x, then multiplies the
    // entire depth-scaled ray by global_ViewInfo.x / global_ViewInfo.x.
    float3 depthRayScale = float3(1.0f / uniforms.ProjectionMatrix[0][0],
                                  1.0f / uniforms.ProjectionMatrix[1][1],
                                  perView.global_ViewInfo.x);
    float3 depthRay = depthRayScale * maxDepth;
    float globalViewInfoScale = perView.global_ViewInfo.x / perView.global_ViewInfo.x;
    float viewRayLength = length(depthRay * globalViewInfoScale);

    float4 surfaceLightSpace = uniforms.LightWorldMatrix * float4(in.PositionWS.xyz, 1.0f);
    float4 cameraLightSpace = uniforms.LightWorldMatrix * float4(uniforms.CameraWorldPosition, 1.0f);
    float3 camera = cameraLightSpace.xyz;
    float3 surface = surfaceLightSpace.xyz;
    float3 cameraToSurface = surface - camera;

    const float3 positiveZ = float3(0.0f, 0.0f, 1.0f);
    float3 cameraPositionDirection = NormalizeBySqrt(camera);
    float cameraDirectionZ = dot(cameraPositionDirection, positiveZ);
    int geometryCase = 0;
    if (cameraDirectionZ > uniforms.LightProperties.z) {
        geometryCase = cameraDirectionZ * length(camera) < uniforms.LightProperties.x ? 1 : 2;
    }

    float3 marchEndpoint;
    if (geometryCase == 1) {
        marchEndpoint = camera;
    } else if (geometryCase == 2) {
        float dz = dot(cameraToSurface, positiveZ);
        if (abs(dz) > FloatFromBits(0x38d1b717u)) {
            float t = (uniforms.LightProperties.x - dot(camera, positiveZ)) / dz;
            marchEndpoint = camera + t * cameraToSurface;
        } else {
            marchEndpoint = float3(0.0f);
        }
    } else {
        // Construct the two cone-boundary rays around the camera-to-surface
        // direction, then intersect those rays with the segment. The AIR uses
        // these branches and thresholds directly, including its NaN fallback.
        float3 cameraToSurfaceDirection = NormalizeBySqrt(cameraToSurface);
        float3 oppositeCamera = -camera;
        float3 cameraDirection = NormalizeByRsqrt(oppositeCamera);
        float3 coneAxis = NormalizeByRsqrt(cross(cameraToSurfaceDirection,
                                                 cameraDirection));
        if (dot(positiveZ, coneAxis) > 0.0f) {
            coneAxis = -coneAxis;
        }
        float3 coneSide = cross(positiveZ, coneAxis);
        float axisDotZ = dot(coneAxis, positiveZ);
        float sineAxis = sqrt(1.0f - axisDotZ * axisDotZ);
        float tangentAxis = sqrt(1.0f - sineAxis * sineAxis) / sineAxis;
        float tangentLight = sqrt(1.0f - uniforms.LightProperties.z *
                                          uniforms.LightProperties.z) /
                             uniforms.LightProperties.z;
        float coneOffsetScale = sqrt(tangentLight * tangentLight -
                                     tangentAxis * tangentAxis);
        float3 coneOffset = coneSide * coneOffsetScale;
        float3 coneBase = cross(coneSide, positiveZ) * tangentAxis + positiveZ;
        float3 boundaryA = NormalizeByRsqrt(coneBase + coneOffset);
        float3 boundaryB = NormalizeByRsqrt(coneBase - coneOffset);

        if (any((as_type<uint3>(coneOffset) & 0x7fffffffu) > uint3(0x7f800000u))) {
            marchEndpoint = surface;
        } else {
            float3 firstPoint = float3(0.0f);
            float3 secondPoint = float3(0.0f);
            float firstT = 0.0f;
            float secondT = 0.0f;
            bool firstFound = false;
            bool secondFound = false;

            if (!(abs(dot(cameraToSurfaceDirection, boundaryA) - 1.0f) <
                  FloatFromBits(0x3a83126fu))) {
                float3 crossDirections = cross(boundaryA,
                                               cameraToSurfaceDirection);
                float3 crossOrigin = cross(boundaryA, oppositeCamera);
                firstT = dot(crossOrigin, crossDirections) /
                         dot(crossDirections, crossDirections);
                firstPoint = camera + firstT * cameraToSurfaceDirection;
                firstFound = true;
            }

            if (length(boundaryA - boundaryB) > FloatFromBits(0x38d1b717u) &&
                !(abs(dot(cameraToSurfaceDirection, boundaryB) - 1.0f) <
                  FloatFromBits(0x3a83126fu))) {
                float3 crossDirections = cross(boundaryB,
                                               cameraToSurfaceDirection);
                float3 crossOrigin = cross(boundaryB, oppositeCamera);
                secondT = dot(crossOrigin, crossDirections) /
                          dot(crossDirections, crossDirections);
                secondPoint = camera + secondT * cameraToSurfaceDirection;
                secondFound = true;
            }

            uint intersectionCount = uint(firstFound) + uint(secondFound);
            if (intersectionCount == 0u) {
                marchEndpoint = surface;
            } else if (intersectionCount == 1u) {
                marchEndpoint = firstT == 0.0f ? secondPoint : firstPoint;
            } else if (firstT * secondT > 0.0f) {
                bool chooseSecond;
                if (!(dot(cameraPositionDirection, -positiveZ) >
                      uniforms.LightProperties.z)) {
                    chooseSecond = secondT < firstT;
                } else {
                    chooseSecond = secondT > firstT;
                }
                marchEndpoint = chooseSecond ? secondPoint : firstPoint;
            } else {
                marchEndpoint = secondT > firstT ? secondPoint : firstPoint;
            }
        }
    }

    if (length(marchEndpoint - camera) > viewRayLength) {
        return float4(0.0f);
    }

    float4 clippedSurface = surfaceLightSpace;
    float4 cameraToSurface4 = surfaceLightSpace - cameraLightSpace;
    float surfaceDistance4 = length(cameraToSurface4);
    if (surfaceDistance4 > viewRayLength) {
        clippedSurface = cameraLightSpace +
                         cameraToSurface4 * (viewRayLength / surfaceDistance4);
    }

    float3 rayDelta = marchEndpoint - clippedSurface.xyz;
    float rayLength = length(rayDelta);
    if (rayLength == 0.0f) {
        return float4(0.0f);
    }
    float maxRayLength = min(rayLength, viewRayLength);
    float3 rayDirection = NormalizeByRsqrt(rayDelta);
    float3 rayStart = marchEndpoint - rayDirection * maxRayLength;

    float sampleStep = maxRayLength * uniforms.VolumetricNumSamplesRcp;
    float sampleStep64 = sampleStep * 64.0f;
    float sampleCount = uniforms.VolumetricNumSamples * 0.015625f;
    float jitter = RandIndices[GetRandIndex(in.PositionVS.xy)] *
                   (maxRayLength * uniforms.VolumetricNumSamplesRcp);
    float scatteringScale = uniforms.VolumetricLightCollisionProbability *
                            sampleStep64 *
                            (uniforms.VolumetricLightIntensity *
                             FloatFromBits(0x3da2f983u));

    float3 accumulated = float3(0.0f);
    float sampleIndex = 0.0f;
    while (sampleIndex < sampleCount) {
        float remainingDistance = maxRayLength - sampleIndex * sampleStep64;
        float sampleDistance = sampleIndex * sampleStep64 + jitter;
        float3 samplePosition = rayStart + sampleDistance * rayDirection;
        float4 lightClip = uniforms.LightProjectionMatrix *
                           float4(samplePosition, 1.0f);
        float2 lightUV = lightClip.xy / lightClip.w;
        lightUV = lightUV * 0.5f + 0.5f;
        lightUV.y = 1.0f - lightUV.y;

        float sampledDepth = pointLightShadowDepth.sample(pointSampler,
                                                           lightUV,
                                                           level(0.0f));
        float projectedRayDepth = uniforms.LightProjectionMatrix[3].z /
                                  (sampledDepth -
                                   uniforms.LightProjectionMatrix[2].z);
        float distanceFromLight = length(samplePosition);
        if (distanceFromLight < projectedRayDepth) {
            float inverseDistance = 1.0f /
                                    (distanceFromLight +
                                     FloatFromBits(0x38d1b717u));
            float3 normalizedPosition = NormalizeByRsqrt(samplePosition);
            float axialCosine = max(dot(normalizedPosition, positiveZ), 0.0f);
            float scatterFactor = 0.0f;
            if (!(axialCosine < 0.0f)) {
                float radialFalloff = saturate(1.0f -
                    length(-samplePosition) / uniforms.LightProperties.x);
                float axialFalloff = saturate(
                    (axialCosine - uniforms.LightProperties.z) /
                    max(uniforms.LightProperties.w - uniforms.LightProperties.z,
                        FloatFromBits(0x3727c5acu)));
                scatterFactor = axialFalloff * radialFalloff;
            }

            float3 volumeColor = ReadVolumeTexture(volumeMode, uniforms,
                                                   lightVolumeTexture, lightUV,
                                                   samplePosition, depthSize);
            float attenuationNear = exp(-distanceFromLight *
                uniforms.VolumetricLightCollisionProbability);
            float attenuationFar = exp(-remainingDistance *
                uniforms.VolumetricLightCollisionProbability);
            float attenuation = inverseDistance * inverseDistance;
            accumulated += scatteringScale * attenuation * scatterFactor *
                           volumeColor * attenuationNear * attenuationFar;
        }
        sampleIndex += 1.0f;
    }

    float3 litVolume = accumulated * uniforms.LightIntensity;
    litVolume *= uniforms.LightColor;
    float exposure = exposureTexture.read(uint2(0u, 0u), 0).r;
    if (exposure == 0.0f) {
        exposure = FloatFromBits(0x3c23d70au);
    }
    return float4(litVolume * exposure, 0.0f);
}

fragment float4 LightVolumePS(
    VolumeFragmentInput in [[stage_in]],
    constant PerView& perView [[buffer(0)]],
    constant LocalUniformsPS& uniforms [[buffer(1)]],
    texture2d<float> Exposure [[texture(0)]],
    sampler PointSampler [[sampler(0)]],
    depth2d<float> PointLightShadowDepth [[texture(1)]],
    texture2d<float> LinearDepth [[texture(2)]]) {
    return EvaluateLightVolume(in, perView, uniforms, Exposure, PointSampler,
                               PointLightShadowDepth, LinearDepth, LinearDepth,
                               NoVolumeTexture{});
}

fragment float4 LightVolumeTexturedLightSpace(
    VolumeFragmentInput in [[stage_in]],
    constant PerView& perView [[buffer(0)]],
    constant LocalUniformsPS& uniforms [[buffer(1)]],
    texture2d<float> Exposure [[texture(0)]],
    sampler PointSampler [[sampler(0)]],
    depth2d<float> PointLightShadowDepth [[texture(1)]],
    texture2d<float> LightVolumeTexture [[texture(2)]],
    texture2d<float> LinearDepth [[texture(3)]]) {
    return EvaluateLightVolume(in, perView, uniforms, Exposure, PointSampler,
                               PointLightShadowDepth, LightVolumeTexture,
                               LinearDepth, LightSpaceVolumeTexture{});
}

fragment float4 LightVolumeTexturedScreenSpace(
    VolumeFragmentInput in [[stage_in]],
    constant PerView& perView [[buffer(0)]],
    constant LocalUniformsPSScreenSpace& uniforms [[buffer(1)]],
    texture2d<float> Exposure [[texture(0)]],
    sampler PointSampler [[sampler(0)]],
    depth2d<float> PointLightShadowDepth [[texture(1)]],
    texture2d<float> LightVolumeTexture [[texture(2)]],
    texture2d<float> LinearDepth [[texture(3)]]) {
    return EvaluateLightVolume(in, perView, uniforms, Exposure, PointSampler,
                               PointLightShadowDepth, LightVolumeTexture,
                               LinearDepth, ScreenSpaceVolumeTexture{});
}
